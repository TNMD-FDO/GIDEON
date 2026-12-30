# Long context

The `long-context` suite reads whether a generator finds and uses one fact
deep in a long input. It never grades a summary or reasoning across documents.
The opinions come from the public case-law corpus alone. The cases and their
slice lists stay in the export.

## What a case is

Each line of `find.jsonl` names one answer opinion, an ordered list of filler
opinions, a depth and a question kind. Each opinion is a source id and the
SHA-256 of its canonical text. The record supplies the name, court and decided
date in each heading. A label belongs to a case and an opinion, so changing
the number of fillers leaves the answer label alone.

- `statute` asks which opinion cites a particular United States Code section.
  Code renders the section from its citation key and checks the opinion label.
- `date` asks when the opinion containing a quoted sentence was decided.
  Code checks the answer against the recorded date.
- `source` asks which opinion contains a quoted sentence. Code checks the
  opinion label.

The two quote kinds store start and end character offsets. The runner takes
the sentence from the verified text at run time. Neither the opinion text nor
the model's reply goes into the set.

The answer's `cluster_id` is `opinion-cluster-<number>` from the record.
A correction appends the next id in the `long-context-001` series and names
the old id in `supersedes`. Keep the earlier line intact. Update the four
slices together, with the successor among the active cases.

## Drawing and reviewing cases

On the GPU box, choose a seed and a new output directory outside the checkout:

```sh
sudo python3 -B -m tools.longcontext.draw --seed SEED --out DIRECTORY
```

The draw takes 20 cases by default, seven `statute`, seven `date` and six
`source`. Use `--count` to change the size or `--generation` to name a built
or live production case-law generation. The default is the live one.

The seed orders up to 8,192 ready, unsuperseded opinions by court and decade.
Each needs a case name and a decided date neither approximate nor contradicted.
The draw skips opinions whose court the court map cannot name. Answer
opinions run from 1,000 to 48,000 characters and each comes from a distinct
opinion cluster. A statute needs a section citation in the record. A quote
must be a whole sentence of 80 to 400 characters in a court-opinion section,
free of citation spans and occurring just once in that opinion.

A filler cannot share the answer's opinion cluster or duplicate cluster,
repeat the quote, give the same date on a date case, or carry the statute's
citation key or its section number as a whole word on a statute case. The
draw counts each block once with the served tokenizer and keeps fillers until
the total exceeds the longest length by 15%. It spreads depths across each
kind and across the screen. The manifest records the seed, generation,
corpus lockfile, model, case counts and hashes alongside the draft.

Review the draft off the box. Run intake from the checkout, first with
`--dry-run` to check the batch and then without it to append:

```sh
python3 -m tools.longcontext.intake DIRECTORY/manifest.json --reviewer ROLE --on YYYY-MM-DD --dry-run
python3 -m tools.longcontext.intake DIRECTORY/manifest.json --reviewer ROLE --on YYYY-MM-DD
```

Intake checks the pinned case prefix, the draft and each line, adds the
review, and refuses an answer cluster shared within the draw or with an
active case. It writes the cases and the [slice lists](../slices/README.md)
together.

## Reading limits

The [definition](../../../../gideon/evaluation/longcontext.py) and
[runner](../../../../gideon/evaluation/longcontext_slice.py) size each prompt
with the served tokenizer. The ceiling is the smaller of the requested
length and the served window less 64 answer tokens and 256 tokens of margin.
The floor is 97% of that ceiling, rounded down. A longer input takes more
of the same fillers. Only the final filler may be cut, at a paragraph end.
The answer opinion stays whole. Its requested depth is a share of filler
characters. The row reports the share of prompt tokens before its heading.
A tokenizer can change the fillers sent and the depth reached.

To check sizing alone on the box, run
`sudo python3 -B -m tools.longcontext.assemble --length 524288`. This uses
the requested length as the window and sends no completion. An in-band count
alone cannot show whether the model can answer at that length.

A box holding another corpus reads cases whose answer opinion or pinned text
is missing as `answer-dropped`. Missing fillers are skipped and counted.
A slice longer than the served window refuses every case before a request.

A valid row passes even for a wrong answer. A reply scores one only for the
expected label alone among the labels sent, or the expected date alone among
the dates read. A cut reply scores zero. A problem fails the row and has no
score. The run reports the screen and full slice separately. The score never
gates the run, and a paired decision needs at least 20 distinct answer clusters.
