# The feedback packet

Users rate General's and Legal's answers with a thumb up or down, and `gideon proposals` counts Legal's ratings and never shows their text. Once a month an office's computer systems administrator (CSA) turns the month's thumbs-down turns into a **candidate packet**: one plain-text page, read on the box by a person, holding each disliked turn's question and answer beside its ids. The person reads the page, writes candidate questions for the evaluation set **in their own words**, and deletes the packet when they are done. No one else reads it, nothing leaves the box with it, and no backup set carries it.

## 1. Who runs it, and when

A CSA runs the command as root on the box, once a month after the month ends, from the install home as every command runs:

```sh
gideon eval candidates --out /root/candidates/<YYYY-MM>
```

On the build box, run the command and read the page outside the agent session, sharing only IDs and counts with the session.

`--month YYYY-MM` names another month. Without it, the command reads the previous calendar month in the office's time zone (`timezone` in the site file). The month runs from its first midnight in office time to the next month's, so a rating made late on the last day belongs to that month.

The command reads the frontend's own feedback rows over the Postgres container's socket, as the converge already does. It recreates nothing and changes no setting, so it can run during the working day.

## 2. Where the packet goes

`--out` names a directory the command creates, or an empty one root already owns. The convention is `/root/candidates/<YYYY-MM>/`, so create `/root/candidates` once, as root, and let each month's run create its own directory. The command refuses any other kind of place:

- a relative path;
- anything inside a backup set's sources, the backup staging directory, or the install home `/opt/gideon`, so that by design a rebuilt box does not carry a packet;
- anything inside a git checkout, so no export or commit can reach it;
- a file, a directory that is not empty, or an empty directory root does not own, because a packet is written whole and the command never writes one over another.

The directory is made mode `0700` and both files `0600`, root's alone:

| File | Holds |
|---|---|
| `candidates-<YYYY-MM>.txt` | the page: the questions and answers, one section per thumbs-down turn |
| `manifest.json` | no question or answer: the month, the zone, the counts, and each turn's bucket, reason, and ids in the page's order, with the page's line count and SHA-256 |

A second run into the same directory is refused because it is no longer empty, while two runs over the same month into two empty directories write byte-identical files.

## 3. Reading the rows

The command prints four rows and nothing else, and none of them carries a word of a question or an answer:

| Row | Reads |
|---|---|
| `load` | the month, the zone, and the window as epoch seconds |
| `read` | the month's ratings, how many were thumbs down, how many of those are unreadable, and any skipped rows |
| `write` | the page's path, its line count, and its SHA-256; the manifest beside it |
| `summary` | the thumbs-down turns by bucket, the refused ones by guardrail family |

A month with no thumbs-down still writes its page and manifest, the page holding its header alone. The exit code is 0 when all four rows are `ok`.

## 4. Reading the page

Open it on the box, as root, and nowhere else:

```sh
sudo less /root/candidates/<YYYY-MM>/candidates-<YYYY-MM>.txt
```

Do not copy the page, or a line of it, off the box, into an issue, a chat, an email, or a file inside a checkout.

The page opens with three lines: the first gives the month, the zone, and the format, the second is the reminder never to copy a line, and the third gives the counts. A short guide to reading it follows, covering what each bucket means, the rule for writing a candidate, and where this runbook is, so the page explains itself at a shell. Then comes one section per turn, grouped by bucket:

```
== turn 3 of 7 | answered | reason not_helpful | rated 2026-09-14T15:02:11Z
chat: <chat id> | message: <message id> | model: <model id>
feedback: <feedback id>
-- question --
<the question as the user asked it>
-- answer --
<the answer the user rated>
```

The reason is the word the user picked from the thumbs-down form's fixed list: `dont_like_the_style`, `too_verbose`, `not_helpful`, `not_factually_correct`, `didnt_fully_follow_instructions`, `refused_when_it_shouldnt_have`, `being_lazy`, or `other`. It is the user's own label, so it says what they disliked and is no finding about the answer. The page shows `none` for a rating saved without a reason, and also for a stored value outside those eight words, such as a word left from an earlier thumbs-up, because only the list's own words are read.

The question is the message the rated answer replied to, and the answer is the one the user rated, as it stood when they rated it: a later regeneration or the chat's deletion does not change it. Nothing is shortened. A missing text reads `(absent)`.

## 5. What each bucket means

Code decides the bucket by comparing the stored answer with the release's own fixed texts, and no model reads anything.

| Bucket | The stored answer | What it suggests |
|---|---|---|
| `refused` (with the family: `deadline`, `guidelines`, or `sentence-credit`) | ends with that guardrail's fixed refusal, alone or after the part of the answer released before it | the user may think the refusal was wrong; that is a false-refusal report, taken up by the guardrail review rather than as a candidate case |
| `stamped` | ends with the citation stamp, "General does not verify citations." | the complaint may be about a citation, which General cannot check; a research question is a candidate for Research rather than General |
| `answered` | any other answer | a plain candidate: the answer missed, and a better one can be written down |
| `unreadable` | missing or empty, or the rated message was not the assistant's | a record problem: report it with the turn's ids from the manifest, not its text |

### A Legal turn

A Legal turn shows `model: gideon-legal` on its id line. No Legal answer is `stamped`, because the citation stamp is General's alone. Legal stores its answer in one of two looks, the display an administrator picks for the Legal chat: `cards`, the default, with the answer in boxes beside a table of its sources, or `inline`, with the citations written into the text. Which cues a section can show depends on the look.

Legal's four fixed notices read `answered`, and each is recognized by its opening words. The abstention notice opens "Legal found nothing in GIDEON's corpus that supports an answer to this question." The scope notice, shown in place of the abstention notice when Legal declines to answer because a question names only courts GIDEON does not hold, opens "The court you named," when one court was named and "The courts you named," when several were, and it goes on to list the courts GIDEON does hold. The empty result opens "Legal found no holding on this in GIDEON's corpus." The notice that Legal could not match an answer to what it found opens "Legal found passages on this question but could not give an answer it could match to them."

An ordinary Legal answer reads `answered` whatever warning it carries. The thin-support warning, which opens "Support for this answer is thin", appears in both looks. The line saying the answer reached Legal's length limit and was cut short, and the summary of sentences Legal removed, appear in the `cards` look alone, since the `inline` look leaves both out.

A Legal guardrail refusal reads `answered` too, unlike General's, because the bucket goes by how an answer ends and Legal's refusal is followed by its search line, the sentence naming the courts searched and the date of the case law. When Legal had already shown checked text before the guardrail stopped it, the footer opening "Quotes and pincites verified against GIDEON's corpus text" follows the search line as well; a stop before any checked text has the search line and no footer.

The refusal is counted instead from the turn's own record, which no reading of the answer's words is needed for. Legal logs every turn it answers under the rated message's id, and a turn the guardrail stopped is logged as tripped with its guardrail family. `gideon proposals` joins each thumbs-down in its window to that record, and its `feedback` row counts the down ratings `refused` by family and `unjoined` where the turn left no record to read, a rating that is then neither refused nor answered. The totals cover every thumbs-down the report read, from the kept turns or from the frontend's rows. The kept-turn review, `gideon feedback review --reviewer <role-id>`, labels a thumbs-down on a refusal with its family, but only for a kept turn waiting in its queue, so an office with `retention.kept_turns: off` has the totals and no turn to open there. For such a rating, the `guardrail` section's report row gives the chat and message ids when the chat tripped inside that section's thirty days, as [docs/runbooks/guardrail.md §3](guardrail.md#3-the-monthly-review) describes. A thumbs-down on an older refusal raises the family total, and it has a report row only when the same chat tripped again inside those days, a row that names the chat and not which of its turns tripped. A Legal refusal is reported to the guardrail review as the `refused` row above says, whichever of these found it.

A missing or empty message, or one that was not the assistant's, reads `unreadable` for Legal as for General.

## 6. Writing a candidate

A candidate is a legal research question you write from what a disliked turn shows you about what users ask and where General fell short. The page holds users' own questions and answers, and none of that text may leave the box, so a candidate follows one rule in three parts:

- write it in your own words, and do not paste or retype a line of the page;
- a legal question only: no client, no matter, no case fact, no name, no date that belongs to a real person;
- one question per candidate.

Candidates go in one plain-text file outside every checkout, `/root/candidates/candidates.txt`, with one block per question. Each block opens with a reviewed line naming your role and the day:

```
# reviewed CSA 2026-10-02
What must a defendant show to obtain a Franks hearing on a search warrant affidavit?

# reviewed CSA 2026-10-02
How does the safety valve interact with a mandatory minimum for a drug offense?
```

A block with no reviewed line is not a candidate yet. The same file carries on month after month, and nothing in it came from the page but your reading of it.

## 7. Where a candidate goes next

Run the candidates intake on the server when preparing the next version of the
evaluation set. The [candidates intake procedure](../../eval/sets/eval-v1/research-qa/README.md#candidates-intake)
gives the command, category rules, and commit steps.

The intake appends each reviewed question twice, as an unsigned research case
and as a query for attorneys to grade passages against. Both records carry the
reviewer's role id and the review date. If a question fails the redaction
checks, lacks a valid review marker, or repeats a question in the target set
or the candidates file, the intake names the block by number and writes nothing.

A question adopted from an answer rated with a thumbs-up carries every passage
that answer was given, regardless of which passages it cited. When no record of
those passages was kept, the question carries none, and its passages to grade
come from the retrieval pool instead, as for a question from an answer rated
with a thumbs-down. Once the new
version becomes the released evaluation set, collect those passages in a cited
pool, a file of passages to grade against each query. The grading commands read
the released set, so they can find the new queries after that switch. The
[cited pool and grading instructions](../../eval/sets/eval-v1/judgments/README.md#the-cited-pool)
describe how to prepare the passages and return the grades.

An attorney grades each passage for relevance to the question. A grade of 2 or
3 confirms the passage for drafting. A lower grade sets it aside. The draft uses
only confirmed passages, and an attorney then reviews the answer for sign-off.
The case can count in an evaluation once its answer is signed and the case is
included in the evaluation's list of cases.

`gideon proposals` says when the next version's cut is due. Its `eval-set-cut` row fires when 30 reviewed candidates wait or the oldest has waited 90 days, both starting values. A row that fires proposes the cut; the developer decides it.

When the intake appends to the checkout's own set, it rewrites the first line of each block it took from `# reviewed <role-id> <date>` to `# taken <eval-vN> <role-id> <date>`, keeping the rest of the line. A taken block no longer counts as waiting and later runs pass over it; the review keeps reading its block id. The intake holds the review lock from its read to its last write, so it cannot run beside a review sitting: if one is open, wait for it to end.

## 8. Deleting old packets

A packet is the one file on the box that holds users' text outside the frontend's database, so delete each month's directory once its candidates are written and the guardrail review has read its reports (`guardrail.md` §3):

```sh
sudo rm -r /root/candidates/<YYYY-MM>
```

Keep `candidates.txt`, since it holds only your own words.

## 9. Refusals and their fixes

A refusal before the run starts prints on stderr, writes nothing, and exits 1. A refusal at a stage prints as that stage's `refuse` row, and nothing is written when the read refuses.

| Refusal | Fix |
|---|---|
| `this command must run as root` | Run `gideon eval candidates --out <dir>`. |
| the site file's findings | Correct the site file, then retry. |
| `month must use YYYY-MM with a valid month` | Supply `--month YYYY-MM`, such as `--month 2026-09`. |
| `The packet output path must be absolute.` | Name an absolute directory under `/root`, such as `/root/candidates/<YYYY-MM>`. |
| `The packet would be carried by a backup set or the install home.` | Same: a directory under `/root`. |
| `The packet would be inside a checkout.` / `The output path could not be checked for a checkout.` | Name a directory outside every checkout. |
| `The packet output path is not an empty directory.` / `The packet output directory is not empty.` / `The packet output directory could not be inspected.` | Name an absent path or an empty directory; a packet is never written over another. |
| `The empty packet output directory is not root-owned.` | Create the directory as root, or name an absent path. |
| `read` — `snapshot reader command could not run` | Check the stack with `gideon status`, then retry. |
| `read` — `snapshot reader failed with exit code <n>` | Run as root with the stack up, then retry; if it persists, converge the frontend with `gideon apply`, the command that brings the running stack in line with the site file and verifies it. |
| `write` — `packet files could not be written` | Name an absent path or an empty directory outside every checkout, then retry. |
