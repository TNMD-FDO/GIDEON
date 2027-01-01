# Feedback review

GIDEON keeps rated Legal turns so that the office can improve its evaluation questions and review reports of guardrail refusals. The review shows one kept turn at a time at a terminal. Each office's own people read its turns, rule on reports and adopt candidate questions. The rated text, reviews and candidates stay on that office's server. A problem a user tells a person about, rather than rating, is taken as §9 describes.

## 1. What is kept, and who reads it

When `retention.kept_turns` in the site file changes from `off` to an interval, keeping starts once `gideon announcements sync` verifies that the notice is visible and records the switch. This gives users notice before a thumb up or down on a Legal answer can cause the nightly sweep to copy the question and answer into GIDEON's database.

The sweep copies a rating only if its last update falls within the configured interval and at or after the recorded switch. Turning keeping on leaves earlier ratings out. If a user changes an earlier rating after the switch, the new rating can qualify. Changing the interval preserves the start time. Switching off and back on starts a new period, even if no sweep ran in between.

A kept turn can outlast its chat in the frontend. A rating on a General answer stays in the frontend until it is deleted or swept under the retention rules, as with every rating. General's ratings never enter the Legal review queue or the proposals report's rating counts.

With `retention.kept_turns: off`, the proposals report still counts Legal ratings from the frontend's remaining rows, and no new turn is kept. Turns already kept stay in the queue until the next successful retention sweep deletes them. After that sweep, there is no kept turn to open for review.

## 2. Running the review

Run the review as root, with terminal input and output, on the server outside any agent session. Choose the review from the command menu, or run:

```sh
gideon feedback review --reviewer CSA-1
```

The role ID identifies the reviewer's role and assigned number, keeping a person's name out of the candidate file. A computer systems administrator (CSA) can use an ID such as the one above. Other role IDs use the same format as the [candidates intake's role IDs](../../eval/sets/eval-v1/research-qa/README.md#candidates-intake), with a positive number and no leading zero.

A rating made today will wait in the queue after tonight's capture if keeping is on. You can review whenever turns are waiting. On the build server, where releases are prepared, a person runs the review and shares only IDs and counts with an agent session.

## 3. Reading a kept turn

The review shows waiting turns oldest rating first. Its first line gives the turn's position and queue size, the thumb, the down reason, the rating time in UTC and the rating ID. It then shows any applicable notices and the question and answer as kept. No rater is named. Hidden characters are replaced by `�` so that stored text cannot control the terminal. A missing question or answer reads `(absent)`.

The reason is the user's selection from the down-rating form: `dont_like_the_style`, `too_verbose`, `not_helpful`, `not_factually_correct`, `didnt_fully_follow_instructions`, `refused_when_it_shouldnt_have`, `being_lazy`, or `other`. The selection describes what the user disliked. The review shows `none` when no reason from the list was kept, including on up ratings.

Legal stores its answer in one of three looks, the display an administrator picks for the Legal chat. The default `lean` look shows the answer in boxes with no names above them beside a table of its sources, the `cards` look names each box's sources above it, and the `inline` look places citations in the text. Which cues the review can show depends on the stored look.

Legal's four fixed notices can be recognized by their opening words. The abstention notice begins “Legal found nothing in GIDEON's corpus that supports an answer to this question.” The scope notice begins “The court you named,” or “The courts you named,” when Legal declines to answer because the named courts are outside its corpus, and lists the courts GIDEON holds. The empty result begins “Legal found no holding on this in GIDEON's corpus.” When Legal could not match an answer to the passages it found, the notice begins “Legal found passages on this question but could not give an answer it could match to them.”

The warning beginning “Support for this answer is thin” appears in every look when support is thin. The line saying the answer reached Legal's length limit and was cut short appears in the `lean` and `cards` looks. The summary of removed sentences appears in the `cards` look's body alone; a `lean` answer carries it on its status line, which the stored body does not hold. A Legal guardrail refusal is followed by the search line naming the courts searched and the case law date. When Legal has already shown checked text, the footer beginning “Quotes and pincites verified against GIDEON's corpus text” follows the search line.

The review reads a refusal's family from the turn's own record. For example, a down-rated turn stopped by the deadline guardrail displays:

```
The turn record shows a guardrail refusal, family deadline.
```

If the rating has no matching turn record, the review displays “No turn record for this rating.” For an up rating with a matching record, the review shows the count of source IDs or states “The turn record holds no evidence.” Rule on reported refusals as described in [docs/runbooks/guardrail.md §3](guardrail.md#3-the-review).

The `feedback` section of `gideon proposals` counts down ratings `refused` by family and `unjoined` where the rated turn left no matching record. Its totals cover every down rating the report reads, from kept turns or from the frontend's rows. The review labels only the kept turns waiting in its queue. The `guardrail` section's report rows cover down ratings in chats that tripped within its thirty-day window. A down rating on an older refusal raises the family total, and has a report row only when the same chat tripped again within those days.

## 4. The choices

The prompt is:

```
Enter e to write a question, r to reject, s to skip, or q to quit.
```

- `e` opens the question prompt. After you confirm a checked block, the command appends it to the candidates file and records the verdict as `edited`.
- `r` records `rejected` without writing a candidate.
- `s` passes to the next turn and leaves the skipped turn waiting.
- `q` ends the sitting. Turns without a recorded verdict remain eligible for review.

A turn whose content changes after its review waits again. The display includes the previous verdict and review date. If the adopted block is missing from the candidates file, the command reports the number of missing blocks and adoption dates once at the beginning of the sitting, and asks you to acknowledge the loss before continuing. The adopted words were kept only in the file. A turn that can still be reviewed appears with the notice:

> The adopted question is missing from the candidates file, as can happen after a restore. Write it again or reject the turn.

A verdict is recorded only if the turn still matches the record that was shown. A changed turn waits again, and an adopted block already written stays in the file. The summary counts edits, rejections, skips, turns without a verdict, blocks written, keepers without sources and unreadable rows.

## 5. Writing a candidate

A candidate is a legal research question drawn from what the turn shows about what users ask and where an answer succeeds or falls short. Since the rated text stays on the server, follow three rules:

- Write the question in your own words. Do not paste or retype a line of the question or answer.
- Write a legal question only, free of any client's identity, matter, case facts, names or dates belonging to a real person.
- Write one question per candidate.

The command prompts “Write the question on one line in your own words. Enter alone goes back.” It checks the line and shows the block it will append. It then prompts “Press Enter to write the block or b to go back.”

Each block carries the reviewer role, the review date in the office's time zone, the question on one line, and a generated block ID. A question adopted from a thumb-up answer is a keeper. When its turn record holds source IDs, the block carries all of them in a `# sources` line, identifying the passages given to the answer. A keeper without a matching record or evidence carries no sources, as with a question adopted from a thumb-down answer.

For example, two blocks with invented questions, block IDs and source IDs look like this:

```
# reviewed CSA-1 2026-10-02
What must a defendant show to obtain a Franks hearing on a search warrant affidavit?
# block 57c41b6c-1d94-4bb2-9aeb-1ac928a38c36

# reviewed CSA-1 2026-10-02
How does the safety valve interact with a mandatory minimum for a drug offense?
# block d16c077e-2297-4a31-80c8-5c62ad7e8765
# sources fictitious-source-one fictitious-source-two
```

The command writes adopted blocks to `/etc/gideon/candidates.txt`, a root-owned file with mode `0600`, outside every checkout and included in the backup set with the rest of `/etc/gideon`. Let the command append the blocks, so the review records the adoption as well as writing the candidate.

## 6. Where a candidate goes next

The candidates file of a receiving office stays on its own server. The maintaining office runs the candidates intake on its server to add reviewed questions to the released version of the evaluation set. The [candidates intake procedure](../../eval/sets/eval-v1/research-qa/README.md#candidates-intake) gives the command, category rules and commit steps.

The intake appends each reviewed question twice, as an unsigned research case and as a query for attorneys to grade passages against. Both records carry the reviewer's role ID and the review date. If a question fails the redaction checks, lacks a valid review marker, or repeats a question in the target set or the candidates file, the intake names the block by number and writes nothing. A run stopped after its appends and before it marked the blocks is finished by a retry with the same options: the procedure's retry rule shows such a block as already held and marks it taken.

A keeper carries every passage the answer was given, regardless of which passages it cited. When no record of those passages was kept, collect passages from the retrieval pool, as for a question adopted from a down-rated answer. Once the new version becomes the released evaluation set, collect those passages in a cited pool, a file of passages to grade against each query. The grading commands read the released set, so they can find the new queries after that switch. The [cited pool and grading instructions](../../eval/sets/eval-v1/judgments/README.md#the-cited-pool) describe how to prepare the passages and return the grades.

An attorney grades each passage for relevance to the question. A grade of 2 or 3 confirms the passage for drafting. A lower grade sets it aside. The draft uses only confirmed passages, and an attorney then reviews the answer for sign-off. The case can count in an evaluation once its answer is signed and the case is included in the evaluation's list of cases.

The proposals report says when the next version's cut is due. Its `eval-set-cut` row fires when 30 reviewed candidates wait or the oldest has waited 90 days, both starting values. A row that fires proposes the cut, and the developer decides it.

When the intake appends to the checkout's own set, it rewrites the first line of each block it took from `# reviewed <role-id> <date>` to `# taken <eval-vN> <role-id> <date>`, keeping the rest of the line. A taken block no longer counts as waiting and later intake runs pass over it. The review keeps reading its block ID. The intake holds the review lock from its read to its last write, so wait for an open review sitting to end before starting it.

## 7. Refusals and their fixes

The command checks these conditions in order before reading the queue. A refusal prints its problem and fix on standard error and exits 1.

| Refusal | Fix |
|---|---|
| `root is required` | Run `gideon feedback review --reviewer <role-id>` as root, for example with sudo. |
| `the review needs terminal input and output` | Run the review at a terminal on the box, outside any agent session. |
| `the review cannot run from an agent session` | Run the review at a terminal on the box, outside any agent session. |
| `the reviewer role ID is invalid` | Use a role ID such as CSA-1. |
| The site file's findings | Correct the site file, then retry. |
| `the candidates directory /etc/gideon is unavailable` or `/etc/gideon is not a directory` | Run `gideon apply`, then retry. Apply brings the stack in line with the site file and verifies it. |
| `could not inspect the candidates file at /etc/gideon/candidates.txt` | Check access to `/etc/gideon/candidates.txt`, then retry. |
| `the candidates file at /etc/gideon/candidates.txt is a symbolic link` | Remove the link at `/etc/gideon/candidates.txt`, then retry. |
| `the candidates file at /etc/gideon/candidates.txt is not a regular file` | Move the entry at `/etc/gideon/candidates.txt` aside, then retry. |
| `the candidates file at /etc/gideon/candidates.txt must be owned by root and have mode 0600` | Run `sudo chown root /etc/gideon/candidates.txt` and `sudo chmod 0600 /etc/gideon/candidates.txt`, then retry. |
| The feedback review lock could not be taken | Repair access to the feedback review lock, then retry. |
| The feedback review lock is held, or `a review sitting is already open in this process` | Wait for the review sitting or candidates intake to finish, then retry. When the refusal names a holder, follow its printed instruction to check the process. |

After these checks, the command checks whether the candidates file is readable UTF-8 and reads the queue, adoption ledger and turn records. If a read or write fails, follow the printed fix before starting another sitting.

An interrupt during a write is a refusal that identifies how far the command got. The ledger row is written before the file append, and the verdict is recorded after the append. Run the review again as the refusal directs. A turn whose verdict was not recorded waits, and a block missing from the file is named.

## 8. Packets from an earlier release

If this server ran the retired packet command, delete every page that command wrote, along with its manifest where one exists and any partial files that an interrupted write left beside it. These pages held users' questions and answers on disk, and GIDEON no longer reads them.

Check the month directories under the former home `/root/candidates` and every other directory that was supplied to the command with `--out`. A failed or interrupted run may have left a page named `candidates-<YYYY-MM>.txt` with no `manifest.json`, so delete those pages as well. Remove a directory only once it is empty. A run the command refused before writing added nothing to its destination, so leave that directory's other files alone. The command refused a directory that was not empty, so a refused destination can still hold an earlier run's page and manifest. Delete those as above.

## 9. When a user reports a problem

The thumbs are the one signal GIDEON keeps from a user, and they reach a person only through the review queue. A user who finds a wrong citation, thinks a refusal wrong, cannot sign in, or gets no answer also needs a person to tell, and that person is the office's CSA. A problem told to the CSA this way is separate from the report that [docs/runbooks/guardrail.md §3](guardrail.md) reviews, which is a thumbs-down in a chat where the guardrail tripped.

### What to ask for

Ask for the chat's address from the browser's address bar (`https://<hostname>/c/<chat id>`), the date and time shown on the question, whether the chat was Legal or General and the kind of problem. Ask for the time zone as well when the user was outside the office's. An email leaves the server while the chat's text stays on it, so the user sends no question, no answer, and no fact of a case. If an email carries such text anyway, do not forward it.

Use the address whenever the address bar shows a chat ID, even if the question got no answer. The address bar shows none in two cases. A temporary chat is not stored, so it has no address, and a new chat gets its address only once its first request returns, so a first question whose request did not return may have none. Such a problem stands on the date and time, Legal or General, and the kind of problem.

### Which problems are urgent

| Problem | What to do | When the developer hears |
|---|---|---|
| Wrong or invented citation in a Legal answer | Ask whether the citation the user found wrong reached a filing, and how many. Take yes or no and the count alone, without the filing or any fact of the case, because the office's measure counts filings, which a count of problems alone cannot give. | The same business day |
| Someone saw data they should not have seen | Where the `Conflicts-wall incident` page fired, also follow the office's conflicts procedure and that page's row in [docs/runbooks/observability.md §4](observability.md). | The same business day |
| No answer | Run `gideon status` first and follow the firing rule's row in [docs/runbooks/observability.md §4](observability.md). | The same business day while the outage continues: when a rule is firing and its row's steps did not bring answers back, when status shows nothing needing attention and the user still gets no answer, or when status could not check |
| A refusal the user thinks wrong, in either chat | While `retention.kept_turns` names an interval, ask the user to rate a Legal answer down, which keeps the turn for review (§1), and rule on it under [docs/runbooks/guardrail.md §3](guardrail.md). Count it by kind instead when the refusal was General's, when the Legal answer was not rated, or when keeping is off, since then a rating is counted in `gideon proposals` and its turn is not kept. | Through the review when the turn is kept, otherwise in Monday's counts |
| Wrong or invented citation in a General answer | Count it by kind, since General's stamp says it does not verify citations. Ask the same question about a filing, of the citation the user found wrong and no other, since the office's measure counts a bad citation from either chat. | Monday's counts, with the yes or no and the count |
| Refused sign-in or lost password | Send the user to whoever manages the office's directory accounts, because GIDEON signs users in through the directory and holds no password ([docs/runbooks/office-services-setup.md §1](office-services-setup.md)). | Not by this route |

The first three kinds reach the developer the same day because each can call for the urgent fix [docs/runbooks/install-upgrade.md §2](install-upgrade.md) describes, which can be installed at any hour.

### Finding the turn

Sign in to GIDEON as an administrator in a browser outside any agent session and open the address the user sent. The conversation shows “Read only” in place of the message input. Cancel any dialog that asks you to confirm a prompt, because a send from this view would land in the user's chat as the user's own. Do not reach the chat through the Admin Panel's list of a user's chats: each row there has a delete button that removes the user's chat, and the view it opens offers “Clone Chat”, which copies the conversation into your own account.

Find the question by the time the user sent, since a reply shows no time in this view while the user's own messages do. Your browser shows that time in its own time zone. A page that returns to the home screen means the ID is wrong or the chat is gone, deleted by its user or swept under `retention.chats`. The chat's audit rows stay on the server for a year either way.

For a Legal chat, run this on the server:

```sh
gideon audit query --chat <chat id> --since <YYYY-MM-DD> --until <YYYY-MM-DD>
```

Start with the question's whole day as both bounds, because the row carries the time its turn ended, which can fall after midnight. `--since` and `--until` take office time, so convert a time from another zone first; [docs/runbooks/observability.md §6](observability.md) gives the flags' forms. Each Legal Research turn writes one `research_turn` row when it ends, showing the time in office time, the user ID, the chat ID, the outcome, the route, the support level, and counts of the documents and passages returned. Add `--json` for the whole row, with the returned passages' IDs.

Pass on a row only when it is the reported turn's: the first whose time follows the question's and, where the chat has a later question, comes before it, with an outcome that fits the problem. A request that failed before GIDEON admitted it writes no `research_turn` row, so a retry's row can follow the reported question in its place. A request the conflicts wall refused writes a `conflicts_wall_denial` row instead, and such a row for the chat is an incident, followed under the `Conflicts-wall incident` row of [docs/runbooks/observability.md §4](observability.md). When the turn cannot be told from the rows returned, because none matched, an earlier turn of the same day matched in its place, or two rows fit, run the query again with the bounds widened or dropped. A turn still not identified goes on as its chat ID and time with no row. A General chat writes no `research_turn` row, so its chat ID, time, and kind stand alone, and a problem with no address has no chat ID to query by, so it goes on as its time, its chat, and its kind.

### What reaches the developer

What goes to the developer is the release that served the turn, which the matched row's `--json` form records, or where no row was identified the release `gideon --version` prints, named as the one installed when the problem was looked into. With it go the kind of problem, the chat ID where there is one, the date and time, and the audit row's IDs and counts where a row was identified. A wrong or invented citation adds the yes or no on a filing and the count, and no answer adds the firing rule's name or the status result. No question or answer text, no fact of a case, and no person's name goes with it, because the developer needs only enough to find the turn and judge the fix.

The urgent kinds go the same business day. The waiting kinds go as counts by kind every Monday, with General citations' yes or no on a filing and their count. Make the tally of the week's problems whether or not the `Proposals waiting` email arrived ([docs/runbooks/observability.md §10](observability.md)), since a week of problems that put nothing in the queue fires no nudge. On the build server, do all of this outside any agent session and give an agent session IDs and counts alone, as §2 says of the review.

### At a receiving office

The route to the developer is the maintaining office's, because the developer works there. A receiving office handles each problem within the office, and nothing about an individual turn goes to the developer.

### What to tell users

The CSAs paste this paragraph into the email that introduces a release to the office, replacing the two addresses in angle brackets with the office's own:

> If you run into a problem while chatting with GIDEON, such as a wrong or invented citation, a refusal you think was wrong, or no answer at all, please send your information to `<problems address>`. We take problems in the order they arrive and answer during business hours. Send the chat's web address from your browser (`https://<hostname>/c/<chat id>`), the date and time of your chat, whether it was Legal or General, and what the problem was. Do not paste the question, the answer, or any case facts. For a sign-in or password problem, please send a support request to `<support address>`.
