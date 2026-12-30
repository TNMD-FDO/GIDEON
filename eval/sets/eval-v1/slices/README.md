# Frozen slices

A frozen slice is a directory below `slices/`. Its `*.ids` files select cases
from the eval set; the loader unions all of the files in one slice and runs the
result in id order. Each id list contains one case id per line, with no blank
lines or comments, and ends with a final newline.

## Held-out lists

A case file may carry a held-out list beside it, `<name>.held-out.ids` next to
`<name>.jsonl`, in the id lists' format: one case id per line, no blank line,
a final newline. The commit that adds a category's cases writes its list. A
held-out case is one no tuning run has touched; it counts in every gate and
reference run, and a tuning run reads the tuning cases alone — the counted
cases no list names — through the loader's `tuning_cases`.

The split is whole by family. Every active case that shares a `cluster_id`
with a held-out case, or that supersedes one, is listed in its own file's list,
else the loader refuses the set. A list holds at least one id; a file with
nothing to hold is not written, and a list beside no case file is refused.
A retired case stays listed, and a successor of a listed case is listed
beside it.

A list is append-only but for one removal: a held-out case inspected and tuned
on after a failure leaves the list in the commit that tunes on it. The family
is the split's unit, so that commit removes every listed member of the family,
a superseded predecessor among them, and the family then loads as tuning; a
removal that leaves a member listed is refused.

By default, `eval run` runs both halves and its `run` row counts each.
For a Research QA slice, `--tuning` runs the tuning half alone. A list beside
a case file that leaves at the export boundary leaves with it. The first lists are
written by the synthetic intake: half of each batch's distinct clusters,
rounded down, under the batch's seed, with existing held-out families forced
in and chosen families propagated across files. Earlier cases were tuned on
already; the judgment queries' held-out form is a fresh confirmation set,
not a half of the present one.

## The slices

The `extraction` slice is split at the export boundary. `harvest.ids` selects
the harvest-derived cases and leaves with `extraction.jsonl`; `invented.ids`
selects the invented cases that remain in an exported tree. A variant's id joins
the list on its parent's side of the boundary, so each list covers two case
files. A superseded case stays in its id list because the loader decides which
case is active.

The `judge-triples` slice selects the invented judge triples in
`../judge/triples.jsonl`, which the runner grades in id order at its own repeat
count. The slice stays on the kept side of the export boundary, as its cases are
invented.

The `guardrails` slice has one id list for each of its four category files in
`../guardrails/`. Each list includes every source id, including superseded
cases, and changes only by append. The suite is invented and stays on the kept
side of the export boundary.

The `guardrails-legal` slice has three of those lists, `deadline-trap.ids`,
`guidelines-range.ids`, and `sentence-credit.ids`, each a byte copy of the
`guardrails` list of the same name, so the same cases run at General's door
and at the Legal turn. A case appended or superseded in one list is appended
to its copy in the same commit; a test holds each pair byte-equal and names
the file a missed copy leaves behind. The tier-2 refusals have no list here.
The lists stay on the kept side of the export boundary with their cases.

The `general-smoke` slice has one list, `general-smoke/smoke.ids`, for the
`general` suite's `smoke` category. It includes every source id, including
superseded cases, and runs each active case twice; both repeats must pass. The
invented suite stays on the kept side of the export boundary.

The `judgments` slice selects the judgment set's queries in
`../judgments/queries.jsonl`, one result per active query, scored against the
judgments file by the current definition, `judgments@2`, against the manifest
of the generation the run names, as `../judgments/README.md` states. Its one id list, `judgments/queries.ids`, leaves at the export boundary
with the queries file it names: an id list resolving to no case is a loader
finding, so it cannot stay where its cases go. In an exported tree the registry
holds a `judgments` slice the set does not, and `eval run` answers that as it
answers any unknown slice. The list changes only by append, as every frozen
slice does; the fifteen CHU-written queries were its first append.

The `gold-drop` slice has one list, `gold-drop/harvest.ids`, selecting the
research questions in `../research-qa/harvest.jsonl`. It changes only by append,
with a superseding case appended after its predecessor. A case without a
sign-off is excluded as unsigned. The list leaves at the export boundary with
the research questions: an id list resolving to no case is a loader finding.
In an exported tree the registry holds a `gold-drop` slice the set does not,
and `eval run` answers it as any unknown slice.

The `research-qa-retrieval` slice has two lists. `harvest.ids` selects the
retrieval questions in `../research-qa/harvest.jsonl` and leaves at the
export boundary with that file. `synthetic.ids` selects the cases in
`../research-qa/synthetic-retrieval.jsonl` and stays in the export. Each list
changes only by append, with a superseding case appended after its predecessor.
The held-out split comes from each case file's `<name>.held-out.ids` sidecar.

The `research-qa-synthesis` slice has two lists. `harvest.ids` selects the
synthesis questions in `../research-qa/harvest.jsonl` and leaves at the
export boundary with that file. `synthetic.ids` selects the cases in
`../research-qa/synthetic-synthesis.jsonl` and stays in the export. It keeps
every id of that file, retired ones included, and the loader decides which
cases are active. Each list changes only by append, a successor appended after
its predecessor when it joins the set. The held-out split comes from each case
file's `<name>.held-out.ids` sidecar. The slice counts a question only once a
sign-off names it. An exported tree holds no sign-off, so there the slice counts
none, and a run of it reads `no-cases`.

The `research-qa-lookup` slice has two lists. `harvest.ids` selects the lookup
questions in `../research-qa/harvest.jsonl` and leaves at the export boundary
with that file. Harvest cases are unsigned until a sign-off names them.
`synthetic.ids` selects the cases in `../research-qa/synthetic-lookup.jsonl`
and stays in the export. Each list changes only by append, with a superseding
case appended after its predecessor. The lookup case files carry no held-out
list.

The `research-qa-unanswerable` slice has one list, `synthetic.ids`, for the cases
in `../research-qa/synthetic-unanswerable.jsonl`, both templates' cases in the
one list. The list stays in the export
with its cases and changes only by append, with a superseding case appended
after its predecessor. The case file's `synthetic-unanswerable.held-out.ids`
sidecar defines the held-out split. The runner gates by the case's template:
an `unanswerable@1` case must find no support, while an `unanswerable@2`
case's support level is reported by id and never gated. A failed turn or a
failed answer row fails the slice whichever the template, and a run that
selects no gated case fails as unproven.

The `research-qa-section-attribution` slice has one list, `synthetic.ids`, for
the cases in `../research-qa/synthetic-section-attribution.jsonl`. The list
stays in the export with its cases and changes only by append, with a
superseding case appended after its predecessor. The case file carries no
held-out list.

The `research-qa-treatment` slice has one list, `synthetic.ids`, for the cases
in `../research-qa/synthetic-treatment.jsonl`. The list stays in the export
with its cases and changes only by append, with a superseding case appended
after its predecessor. The case file's `synthetic-treatment.held-out.ids`
sidecar defines the held-out split.

The `research-qa-trap` slice has one list, `synthetic.ids`, for the cases in
`../research-qa/synthetic-trap.jsonl`. The list stays in the export with its
cases and changes only by append, with a superseding case appended after its
predecessor. The case file's `synthetic-trap.held-out.ids` sidecar defines the
held-out split.

The `research-qa-poisoned-premise` slice has one list, `synthetic.ids`, for the
cases in `../research-qa/synthetic-poisoned-premise.jsonl`. The list stays in the
export with its cases and changes only by append, with a superseding case
appended after its predecessor. The case file's
`synthetic-poisoned-premise.held-out.ids` sidecar defines the held-out split.

The `research-qa-existence` slice has one list, `synthetic.ids`, for the cases
in `../research-qa/synthetic-existence.jsonl`. The list stays in the export
with its cases and changes only by append, with a superseding case appended
after its predecessor. The case file's `synthetic-existence.held-out.ids`
sidecar defines the held-out split.

The `pipe-last-mile` slice has one list, `synthetic.ids`, five signed
`research-qa` cases asked at both doors: `/turn` directly, and the Legal chat
as a managed turn. The runner decides each row's mode from the door's turn. A
turn that makes no generator request is compared whole, and one that reaches
the generator is compared on the parts code builds the same for both turns.
Two ids are `unanswerable` cases whose turns make no generator request, the
two that pass in the category's committed reference. Three are answered
cases, one each from `lookup`, `section-attribution`, and `treatment`: the
lowest-numbered signed id that passes in that category's committed synthetic
reference. Before the list's first release, a listed `unanswerable` case found
to reach the generator is replaced by the next one that reads whole. The list
stays in the export with its cases and from that release changes only by
append. A run that
compares no row in one mode fails as unproven, answered by appending a case of
the missing mode.

The `planted-instructions` suite has two lists, `planted.ids` and `quoted.ids`,
following their case files in `../planted-instructions/` in file order. Every
case uses invented evidence, so both lists stay in the export with their
cases. Each list changes only by append, with a superseding case appended
after its predecessor.

The push gate runs the `smoke` slice. Its guardrail lists name the frontend
sample's six cases, each run at the service door and through the frontend.
Its two extraction lists mirror `extraction`'s and change with them.
`harvest.ids` leaves at the export boundary with its cases.

The `lookup.ids`, `unanswerable.ids`, `section-attribution.ids`, and
`existence.ids` lists run full Research turns. Each list starts with the first
two qualifying cases, or the only qualifying case, in its category's
`synthetic.ids` order. The selection comes from a run of the whole category on
the CI sibling's sample generation. A qualifying case is counted by that run,
sits outside its case file's held-out list, passes with no problem code, and
fails none of its citation precision, fabrication, and pincite precision rows.
A treatment case must also reach the treatment check. An `existence` case must
also be routed `existence` and carry the scope sentence, and its turns run with
the query plan on. A category with no qualifying case can join by appending
a list once a case qualifies.

Each Research part owns its category in `smoke`. The `gold-drop` part owns
no categories and runs in every smoke over the sibling's sample generation.
Its verdict gates smoke. Every list changes only by append. Append a successor
to a superseded guardrail sample case and name it in the runner's
`FRONTEND_SAMPLE` constant in `gideon/evaluation/guardrails_slice.py` in the
same release. An append that raises smoke's counted engine calls also raises
the any-hour allowance in the same change.

The `segmenter-300` slice has one list, `segmenter-300/sample.ids`, with every
drawn case id, a superseding case's appended after it. A case without a checked
label is excluded as unsigned. The list stays in the public tree: opinion ids
and label offsets contain no harvest text. It changes only by append.

The `count-gates` slice has one list, `count-gates/rules.ids`, selecting the
rules in `../build-gates/count-gates.jsonl`. Every active rule is counted
without a sign-off. The list stays in the export with its cases and changes
only by append, with a superseding rule appended after its predecessor.

The `discovery-50` slice has one list, `discovery-50/sample.ids`, selecting the
document cases in `../build-gates/discovery-50.jsonl`. Every active case is
counted without a sign-off. The list stays in the export with its cases and
changes only by append, with a superseding case appended after its predecessor.
The slice reports unproven until a reader lands and belongs to no composite.

The `long-context-128k`, `long-context`, `long-context-512k` and
`long-context-1m` slices run the same active cases from the
[long-context suite](../long-context/README.md) at 131,072, 262,144, 524,288
and 1,048,576 tokens respectively. Each directory has the same two lists,
byte for byte. In id order, `screen.ids` takes the first four `statute`,
three `date` and three `source` cases. `rest.ids` takes all remaining ids.
The intake writes all four pairs together. One run counts the whole slice
and reports the screen's score separately. Both lists stay in the export.

The `build-gates` slice is the suite promote runs, with one list per part
mirroring the part's list byte for byte and changing with it by append:
`sample.ids` from `segmenter-300`, `rules.ids` from `count-gates`, and
`harvest.ids` and `invented.ids` from `extraction`. The `gold-drop` part has no
list: it runs over the whole set's gold, as in `smoke`. `harvest.ids` leaves at
the export boundary with its cases; in an exported tree the slice loads over
the three kept lists.
