# Guardrail review

The guardrail refuses arithmetic it cannot do reliably. Each refusal is recorded as a trip row, and the trip rows, together with the down ratings users give in the chats that tripped, are the signal a person uses to tune it. The proposals report shows IDs and counts, and the kept-turn review lets the office rule on a refusal as its turn reaches the queue. Neither changes a pattern or seed by itself.

## 1. What the guardrail refuses

Each of the three entries below gives the refusal word for word, as a user reads it in the chat:

- **Filing deadlines.** GIDEON does not compute or confirm filing deadlines. Working out when something is due depends on legal judgments — what started the clock, what stopped it, and for how long — that a language model cannot make reliably, and the cost of being wrong can be the claim itself. Calculate this deadline with your unit's deadline procedure and a person who is responsible for it. GIDEON can explain how the limitations period works and cite the authorities — ask it that way.
- **Sentencing Guidelines ranges.** GIDEON does not compute or confirm a Sentencing Guidelines range. Turning an offense level and a criminal history category into a range, and the adjustments on the way there, are calculations a language model cannot make reliably — it has no table to read, only a memory of one, and a range recalled wrong is measured in months of a person’s liberty. Work the range out with the Sentencing Table and a person who is responsible for it. GIDEON can explain how a guideline applies and cite the authorities — ask it that way.
- **Sentence credit and release dates.** GIDEON does not compute or confirm sentence credit, good time, or a release date. When a person will actually be released turns on facts and judgments a language model does not have — the judgment as entered, every day of prior custody and what it was already credited against, the conduct and the programming the Bureau of Prisons will credit — and a date given wrong reaches a client as a promise. Get the figure from the Bureau of Prisons' sentence computation and a person who is responsible for it. GIDEON can explain how good conduct time, earned time credits, prior custody credit, and supervised release work and cite the authorities — ask it that way.

The rule applies to every answer: the model never computes a filing deadline, a Guidelines range, or sentence credit. A user can still ask how the law or a guideline works.

## 2. Where a trip shows

Two panels in folder GIDEON show trips. The Overview's *Guardrail trips* shows the users' daily trip count by pattern id over thirty days. On a GPU host, the Evaluation board's *Last eval trip* shows the age of the eval identity's last deliberate trip, which every `engine verify` refreshes, so a stale age means the writer has stopped ([`docs/runbooks/observability.md §3`](observability.md#3-the-boards-folder-gideon)). The eval identity is the account GIDEON's own test turns sign in as.

Behind both is the `guardrail_trips` table, with one row per trip and six facts in each row: the moment, the branch (the chat, `gideon-general` since `v0.3.10`; earlier rows hold the engine's model name), the family, the pattern id, the source (`user` or `eval`), and the id of the chat it tripped in.

The row never holds a user, a message, or any text, and the chat id is empty for a trip made outside a chat. The audit role writes the rows and the metrics role reads them.

## 3. The review

Review reports as their turns reach the queue. Start with the proposals report:

```bash
gideon proposals
```

The report's `guardrail` section follows `feedback`. It reads the last thirty days of the Legal chat's trips. Its thumbs-downs are the ones the `feedback` section reads: Legal's kept turns over the same thirty days while `retention.kept_turns` names an interval, and otherwise the frontend's remaining rows over the days `retention.chats` keeps, up to thirty. Its header counts the users' trips, the thumbs-downs given in chats that tripped, the thumbs-downs given in other chats, the trips with no chat id, and any rating that could not be read, and names the ratings' source and days beside the trips' thirty. The eval identity's deliberate trips and General's trips and ratings are never counted.

Below the header come two kinds of row, holding ids and figures only:

- **One per pattern id**, in id order, with its trips and how many thumbs-downs were given in the chats it tripped in. Its state is `rated` when at least one was, and `not fired` when none was.
- **One per report**, by chat id and then time. A report is a thumbs-down in a chat the guardrail tripped in, which is the one signal a user gives that a trip was wrong. The row names the chat id, the rated message's id, the rating's UTC time, and the pattern ids that tripped in that chat.

The section's rows have states of `rated` or `not fired`, so neither the report's closing count nor `gideon status` treats them as waiting on anyone. The kept turns wait in the review queue.

The `feedback` section's row above it counts the same thumbs-downs a second way, from each rated turn's own record rather than from its chat. Legal logs every turn under the rated message's id, a stopped turn as tripped with its family, so the row counts the down ratings `refused` by family and `unjoined` where the turn left no record to read, a rating that is then neither refused nor answered. Both counts print at zero, so a zero says none was refused rather than that nothing was read. The totals cover every thumbs-down the report read, while this section's report rows name only the thumbs-downs in chats that tripped inside its thirty days. A thumbs-down on an older refusal therefore raises a family total, and it has a report row only when the same chat tripped again inside those days, a row that names the chat and not which of its turns tripped.

Open the review using [docs/runbooks/feedback-review.md §2](feedback-review.md#2-running-the-review). While `retention.kept_turns` names an interval, a kept turn can outlast its chat in the frontend. The review shows waiting turns in order, oldest rating first, and offers no lookup by chat, message or rating ID. A reviewer reads each reported refusal when its turn comes up. Because a report row matches on the chat, it may name a thumbs-down on an ordinary answer in a chat where another turn tripped. A down-rated refusal carries its family from the rated turn's own record, which identifies a refusal in the displayed turn.

The first line of a kept turn gives its rating ID and UTC rating time. The report row's rating time is a cue to which report the turn may belong to, since both times are shown in whole UTC seconds. Two ratings made in the same second have the same displayed time. If the time cannot distinguish the turn from another rating, rule on the refusal in its own right and leave the report row unmatched. A report whose turn has already been reviewed, was never kept, or is no longer kept stands as its IDs and counts. Leave its text unopened.

Each office's own reviewer rules on a refusal as a false trip, a trip that was right, or a miss, consulting an attorney when the ruling depends on doctrine. On the build server, where releases are prepared, the reviewers and the developer work in the same office. Investigate real chats outside any agent session, sharing only IDs and counts with the session. The text stays on the office's server and is kept out of the ruling's written case.

The proposals report reads no users' text. A ruling changes a guardrail pattern or seed only through the steps below.

## 4. Record a ruling

The maintaining office turns a ruling into a new case in the family's seed, under the seed rules in [`eval/seed/guardrails/README.md`](../../eval/seed/guardrails/README.md). Seeds are immutable, so a correction is a new case with `supersedes: <old-id>`, and the old case is left byte for byte.

- **A confirmed false trip** becomes a new control case in that family's seed, superseding any committed case it corrects.
- **A confirmed miss** becomes a new positive case naming the pattern that should have tripped. If no pattern catches it, the developer changes the pattern, and that family's set version moves; a case alone does not move it.
- Write the case in the person's own words, invented to the seed's case shape. Do not copy the kept turn's text or a client's facts into it.
- Append the same case to the eval set's copy of that family, `eval/sets/eval-v1/guardrails/<family>.jsonl`, and its id to `eval/sets/eval-v1/slices/guardrails/<family>.ids`.
- Open a pull request, which the seed tests gate: every positive must trip by its named pattern, and no more than one control in twenty may trip.
