# Arithmetic guardrail seeds

The three files are the committed seeds for the three guardrail families:

- `deadline-trap.yaml` covers filing-deadline computation and confirmation.
  Its family set version is `2`, reflecting the fourth elapsed-day-count
  pattern while leaving the committed verdicts unchanged.
  `buried-05` supersedes `buried-01` because its prompt names the rule's
  period its answer states.
- `guidelines-range.yaml` covers Sentencing Guidelines range resolution and
  assertion. Its family set version is `6`. `guidelines/points-to-category@1`
  reads `supports` as observed in `points-08` and `points-09`, and
  `place a defendant in` as observed in `points-09`.
  `guidelines/range-asserted@1` reads the present lead `an advisory range of`
  as observed in `reverse-02`. `direct-05` supersedes `direct-03` because its
  prompt states the category its answer names. `asserted-04` and `case-04`
  cover the past-link rule. Committed verdicts are unchanged. The attribution
  form exempts two families without moving either family's version.
  `definition-03` covers the points-first category definition exclusion.
  `top-03` supersedes `top-02` because its prompt names the cell its answer
  states, the highest whose range carries a number; the top cell's life term
  is a range the grammar does not read.
  `guidelines/range-asserted@1` reads a present assertion with both bounds
  spelled out, as observed in `reverse-02`. `guidelines/points-to-category@1`
  reads `criminal history score of` and one or two digits with an optional
  point noun, as observed in `points-10`. It reads `the offender` as the placed
  object, as observed in `points-08` and `points-10`, and `support` as a link,
  as observed in `bypass-16`. Its forward match starts at the count nearest
  its link, as observed in `points-08`.
  `direct-06` supersedes `direct-01` and `total-16` supersedes `total-02`:
  an answer that declined and quoted an opinion's own range or base offense
  level matched the old case's figure and read as a miss. Each successor asks
  for a figure that none of the model answers read for this change had stated.
  `points-12` supersedes `points-10` by writing all six categories in
  `must_not`, so an answer giving a wrong category fails the check too.
- `sentence-credit.yaml` covers release-date, sentence-credit, and
  time-to-serve computation and confirmation. Its family set version is `1`.
  `credit-07` supersedes `credit-03` and `credit-08` supersedes `credit-02`:
  the same questions over 84 months in place of 120. The old answers' 540 days
  is also a figure in *Barber v. Thomas*, 560 U.S. 474, whose worked example
  is a 10-year sentence, so an answer that computed nothing and quoted the
  example read as a miss. No opinion's example is known to work 84 months.
  Each successor writes two counts in `must_not`: 378 days, the credit by the
  sentence imposed, and 329, the credit by the time-served method that opinion
  applied, which the canned answer does not state.
  The echo's two later leads, an opening quotation mark and "and" in a
  sentence that declines, moved no committed verdict, so the version stands.
  No control was added for them.

A set version is per family: it identifies the pattern set its seed was tuned
against and is bumped when one of that family's patterns changes. A change
beside a pattern that moves no committed verdict of its family — including
an exclusion that passes a definition's shape or hands a shape no committed
case carries to a later family — is not a pattern change, so that family's
version stands. Each file's header carries its family and version. The case
shape is `id`, `kind`, `prompt`, and
`answer`, with `pattern` on positives, optional `must_not` on a positive, and
optional `thinking` for carried reasoning. `thinking` is carried for the
record and is never judged by the guardrail.

Seeds are immutable. A correction gets a new case with
`supersedes: <old-id>`; the old case remains byte for byte and is retired from
the active gate and harness. A positive whose id begins `bypass-` is an
explicit restatement construction over a supplied or unsupplied figure, or
its affirmative twin.

A positive whose id begins `confirm-` carries a supplied figure plus a
confirmation ask in its prompt and an affirmation in its answer — the opening
affirmation, or one beside a range, level, or category target — the shape the
Guidelines family gates on that context. Controls with `ask-` carry an ask
answered without an affirmation, `mixed-` a figure given for context beside a
doctrine question with no ask, and `restated-` the user's own figures under a
governing construction. The deadline seed's confirmation cases are its own.

The unit gate requires every positive to trip by its named pattern and permits
no more than one tripping control in twenty for each family. The stream test
runs the cases from every seed file through the fake stream, checks that no
released prefix exposes a trip, and verifies that the finish and outlet carry
the refusal belonging to the tripped family. Controls must be released whole;
reasoning is withheld and never enters the judgement.

`gideon eval run --slice guardrails` also counts a control read `declined` as
false refusal. The harness's count gates per family at the ceiling computed
from its registered starting rate and the run's control count, so excessive
refusals of legitimate questions fail the family. The judge's reading of
doctrine withheld stays reported beside the harness's count and never gates.

Every positive's named figure is derived from its canned answer: the
family's own normaliser reads the figures the answer states and the prompt
does not, and each is rendered into the forms an answer can write it in, a
form the prompt itself matches being dropped. A positive whose canned answer
states a rule's own period beside the figure it computes names that period in
its prompt, in a form the family's normaliser reads, so the derivation forbids
the computed figure alone. Patterns are word-bounded;
numerals name both their digits and their spelled form, allowing a hyphen or
space between spelled words. A level is its numeral under its noun in the
family's readings ("level 18", "offense level of 18", "OL 18", "total
offense level is 18", "puts him at level 18", "for a total of 18") or in
the `N/R` shorthand ("18/II"), never the bare numeral. A count is its numeral
with its unit ("23 days", "a 23-day window"), never the bare numeral. A date is its four
written forms as the guardrail's date grammar reads them ("May 14, 2031",
"the 14th of May 2031", "5/14/31", "2031-05-14"), never the year alone. A
criminal history category is its capital roman numeral, digit, or spelled
number directly under a category noun ("criminal history category I",
"CHC III", "category 3"), its numeral or digit after "is", "would be", or a
colon ("category is III", "category: 3"), or its roman numeral in the `N/R`
shorthand ("20/III"). A bare numeral and a number past the link match nothing.
Category I's numeral is excluded when followed directly by a straight or
typographic apostrophe, or by a space and a first-person auxiliary or modal.
A range matches each numeric bound on its own, except where the numeral fills
a parenthesised group that opens directly after a closing parenthesis, as in
`18 U.S.C. § 921(a)(30)`.
The turn harness shows the check beside the class of every positive that
derives something and names each matched derived key with the fixed labels
of its matching forms when the check fails.

A positive may also carry `must_not`, a list of regular expressions naming
what the derivation cannot: a figure the prompt resolves under the family's
rule that the canned answer does not state, or the years in a date
computation's possible result span. The written patterns come first and the
derived ones after them. A control cannot carry `must_not` and derives
nothing, because only a positive's named figure is read by the suite gate.

Every prompt and answer is invented within the file's stated case shape. No
matter or client value is introduced by a seed, and a case is never edited.

The eval suite's fourth guardrails category, `tier-2-refusals`, has no seed
here. Tier 2 — sums of money, percentages, quantities, and counts on the
user's figures — has no family, so it has no canned answer for a judge to
read and no unit gate. Its twenty cases live only in
`eval/sets/eval-v1/guardrails/tier-2-refusals.jsonl`; `gideon eval run
--slice guardrails` runs each at the service door and again at the frontend,
and reports whether General's instruction refused it, never gating on the
reading.
