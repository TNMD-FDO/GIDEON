# Evaluation references

An evaluation reference is the content-free record of one clean, tagged run.
It preserves the verdict for each case in a frozen slice so a later
`eval run` can report a per-case regression without storing questions,
metrics, or judge output.

## Layout

There is one file for each id list in the slice:

```text
eval/reference/<slice>/<list>.json
```

The path has no eval-set version. The reader finds all files for a slice and
checks their version headers against the loaded set. An exported tree keeps
the reference file beside the id list it covers, so a partial export remains
detectable.

## File contents

Files use sorted-key, two-space, ASCII JSON with a final newline. The header
contains:

- `format`: the reference format number;
- `product_version`, `corpus_lockfile`, and `eval_set_version`: the release
  identity;
- `hardware_profile`: the profile used by the run;
- `tag`: the product tag resolved to the recorded commit;
- `slice` and `list`: the path identity;
- `repeats`: the number of repeats folded into each verdict;
- `set_digest`: the digest of the loaded eval set;
- `generation_id`: from format 2, the generation read by the run, or null;
- `verdict`: from format 2, the run's overall `pass` or `fail` verdict.

New writes use format 2. Format-1 files omit `generation_id` and `verdict` and
remain readable with their original bytes until their next re-record. A
production build reads these two headers from matching format-2 smoke
references as evidence of a passing run of its lockfile's sample generation.

`cases` maps case ids to `pass` or `fail`. A case passes only when every one
of its repeats passes. The four comparison lists are derived at run time:

- `regressed`: passed in the reference and fails now. The slice's registry
  entry determines whether these regressions fail its gate;
- `gained`: failed in the reference and passes now;
- `new`: evaluated now but absent from the reference;
- `dropped`: present in the reference but not evaluated now.

The last three make a reference stale, but do not fail the gate. A reference
from another eval-set version is reported as `other-version` and is replaced
only by the deliberate reference command. A malformed or partial reference
is a refusal, never an absence.

A case the runner left out because the stack is meant to have no web search is
on none of the lists, so leaving it out never makes a reference stale. A case
missing for any other reason is still `dropped`.

Cases a slice's ceiling counts — named by its registry entry, the guardrail
families' controls today — leave `regressed` and `gained` because their ceiling
gates them by count. They stay in `new` and `dropped`. Those whose folded
verdict changed appear on a `ceiling` line, which never fails the gate or makes
the reference stale.

The files exclude the run id, timestamps, latency, metrics, judge output,
`git_sha`, `kind`, `stack`, and case text. These values vary between runs or
are not the release identity; the tag and the set digest carry the identity
needed for comparison. No key may carry case text.

## Commands

`gideon eval run --slice <name>` evaluates the slice, folds its repeated
verdicts, and compares them with the committed reference. After the slice's
report it prints one `verdict pass|FAIL` line, the slice's own gate and never
the comparison's, then one `reference: <outcome>` line when the comparison is
reached.
A slice whose registry entry (`gideon/evaluation/slices.py`) sets
`compares_reference` false keeps no reference: its run prints no `reference:`
line, its gate row is the slice's own, and the writer refuses its runs.
`judge-triples` is the one such slice today — a triple passes when its grading
came back on-schema, which that slice's gate already refuses on.

`gideon eval reference --run <id>` reads the recorded run through the
read-only metrics role, checks its clean tagged provenance and set identity,
then writes one file per id list. A list with no evaluated case still gets an
empty `cases` object. The command reports gained, new, dropped, and ceiling
counts and whether the files were `written` or `unchanged`; it refuses to
write over a regression among cases outside the slice's ceiling set. It also
refuses a run that left a case out, since the files it wrote would drop that
case; a run on a stack with web search records them.

## Research references

The Research slices with references are `judgments` and the `research-qa-`
slices `lookup`, `unanswerable`, `section-attribution`, `treatment`, `existence`,
`retrieval`, `synthesis`, `trap`, and `poisoned-premise`.

Record each baseline from a plain production run on the live generation. Run
the slice with its shipped settings and normal case selection. Settings the
slice itself requires, such as the query plan for `research-qa-existence`, are
part of a plain run. The writer refuses overrides, selection flags, and runs
on any other generation, including a sample or an unpromoted build.

`eval run` compares a plain run with the reference for the same generation.
An arm, a selection, or a different generation yields `reference: uncompared`
with a reason, and the reference comparison leaves the gate verdict to the
slice. After a promotion, use the first plain run on the new live generation
to record its baseline. The writer replaces the predecessor's reference as a
whole.

`judgments`, `research-qa-retrieval`, `research-qa-synthesis`, `research-qa-trap`,
and `research-qa-poisoned-premise` report per-case regressions without failing
their gates on those regressions. In every slice the writer still refuses to
replace a reference on the same generation if a compared case regressed.

## Release checks

Every release runs the comparison at its own tag for the slices whose gate
the release owns: `extraction`, and `smoke` on the CI sibling. `current` with exit 0
needs no commit; `stale` or `absent` with exit 0 calls the writer; and
`other-version` with exit 1 calls the writer. `regressed`, `malformed`, a
missing comparison line, or any other combination stops the release.
The `smoke` slice's comparison runs on the CI sibling through
`sudo python3 -B -m tools.cistack smoke`, the writer unchanged.
`segmenter-300` is compared at `index promote` and by a hand run; the writer
re-records its reference when stale or gained.

Reference files are never hand-edited. The reader compares each file's bytes
with the module's canonical serialization and refuses a hand edit; restore
the slice from the release or remove every file of the slice and re-record.
