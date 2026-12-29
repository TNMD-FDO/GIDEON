# Upgrading a pinned model

This runbook takes a model revision proposed by the pin watch through an on-box proof, a merge by a person, and a release tag. The build box is the host declared through provisioning to make the acceptance VM, serve the release registry, and run the organisation's CI runner. Run the proof on the GPU build box whose site selects the affected hardware profile.

## 1. What this runbook decides

This sequence applies to the `generator` role when the pin watch finds that a model repository's default branch has moved past the pinned revision.

The supporting model `embed` has arrived too, and a proposal for it that moves any weight file's digest is a new embedding space, not a routine merge: the vectors already stored were made by the old weights, so it takes a new space id in `models.lock` and a new index generation built from it. The `embed` proposal's checks stay red until a person moves the id and the `embedding_space` block's `revision` together on the branch, recording that the new space has been judged.

The reranker `rerank-2` is the third watched model. A proposal for it moves no stored vector, since the reranker scores passages at each turn and stores nothing, so it needs no new space or generation. It does move the scores a Legal answer's passages are ordered by, and with them the floor below which the answer abstains, so the floor's tuning is read again before the merge.

The pull request changes the revision and its verified `files` record. The box changes only when an operator applies that tree or upgrades to its tag. Apply is the command that brings the running stack in line with the site file and verifies it.

On a no-GPU host this proof cannot run: `engine verify` reports `engine: ok — skipped — no-GPU host`.

An engine **image** bump is taken by an ordinary upgrade and judged by its `engine-verify` stage; follow `docs/runbooks/install-upgrade.md` §2. A move to a different model is a hardware-profile change and a minor release. There is no command here for serving a candidate different model.

## 2. The people and the rule

The developer reads the proposal, runs the proof, merges the pull request, and tags the release. The office's computer systems administrators (CSAs) announce the maintenance window; an attorney sits the synthesis panel when that step arrives. A person makes the merge and the tag; nothing automated merges or tags a model. Keep the proposal branch unmerged until every gate has passed. From the swap onward, a failure calls for the return in `docs/runbooks/model-upgrade.md` §12; leave the pull request open while the bump waits.

## 3. The proposal

Who: The developer.\
Command: `python3 -m tools.pinwatch.hub <repo> <revision>` from the proposal's revision.\
Failure: Keep the pull request open; the box has not moved.

Read the proposed revision, regenerated `files` block, hosted checks, and each research note the pull request lists against that revision. Reprint the block with the command above and compare its paths, sizes, and digests with the branch. If the role's pinned bytes change while a profile memory row names that role, re-judge and update that row on the branch, regenerate the render fixtures, and let the hosted checks pass before the box proof. A failed Hub read prints its fix; correct the repository or revision and retry.

## 4. The window

Who: The CSAs.\
Command: Record the weekend maintenance span with `gideon window set --start "<start>" --end "<end>" --silence "Nightly run overdue"`.\
Failure: If the announcement is late, move the swap to the next weekend.

From go-live, announce the span at least one working day ahead and inform the supervisor. It begins with the branch swap and ends with the closing apply, whether that is the tagged upgrade or the return. Say explicitly that the box will serve a model under test during that span. The frontend shows the model-under-test announcement at the first banner sync after the swap's apply. The announcement includes the window's end time while the recorded window is under way. The first sync after the closing apply or the return removes the announcement automatically. Tell any other project sharing the GPU host. Choose a weekend because the decision run is allowed only in its weekend window. Before the first user is on the box, no announcement is owed, but the same order applies.

The command silences `Nightly run overdue` for the skipped nights and keeps it silenced through the first nightly run after the window ends. Add `--silence "Engine down"` only if you expect the cold recreate to exceed the rule's five-minute period, because it mutes an engine outage for the whole weekend. The silence lengths and recovery steps are in `docs/runbooks/observability.md` §5.

## 5. The comparand

Who: The developer.\
Command: `gideon logs eval-nightly` to find the run id. If needed, run `gideon eval run --slice guardrails` before the window.\
Failure: Without a complete recorded comparand, do not swap.

Before the swap, find a complete `guardrails` run under the outgoing model for the release's eval-set version. The nightly service's journal prints its `record` row, `run <run id> recorded (…)`; the Evaluation board also shows the newest run by suite and kind (`docs/runbooks/observability.md` §3). Record that id. If none qualifies, run the plain command on a night before the announced window and take the id from its `record` row. Check that the run is complete and recorded, not merely that its command exited.

## 6. The swap

Who: The developer on the GPU build box.\
Command: `sudo python3 -B -m gideon render --diff`, then `sudo python3 -B -m gideon apply` from the proposal checkout.\
Failure: Stop on an unexpected recreate row; a failed apply calls for `docs/runbooks/model-upgrade.md` §12.

Bring the box to its newest tag first. Fetch the proposal and make a separate checkout of its branch on the box. Keep the install directory at the outgoing tag, so that a failure after the swap can return the box to that tag from there. Confirm the proposal includes current `main`, and record the exact commit to be applied.

Begin before the nightly timer's 22:00 office hour, or after that night's run has ended. If `apply` refuses because an evaluation holds the engine lock, read the named holder and wait for it to finish. Do not stop a run in flight.

Run every Python command from the proposal checkout with `-B`, including the two commands above, so root leaves no bytecode cache there. The preview's `Services apply would recreate:` row must name exactly `gideon-generator`, `gideon-api`, `gideon-worker`, `gideon-parse-1`, `gideon-parse-2`, and `gideon-egress`. The generator's Compose command contains the pinned `--revision`. The API, worker, parse, and egress services each mount the applying checkout's `gideon` package read-only, so all five mount paths change on the swap. If the row names another service, upgrade the box to the newest tag and reassess before applying this branch.

The `models` stage of `apply` fetches and verifies the new files before `start` recreates the engine. Judge every stage by the command's exit code and its rows. The first banner sync after a successful apply raises the announcement described in `docs/runbooks/model-upgrade.md` §4. **After** a successful apply, stop `gideon-eval-nightly.timer` with `sudo systemctl stop gideon-eval-nightly.timer`, then confirm `systemctl is-active gideon-eval-nightly.service` reports `inactive`. Apply's `timers` stage keeps a stopped timer stopped and names its resume command in its row, so the stop lasts through every later apply until the closing step starts it. If the service is active, wait for its run to finish before continuing.

## 7. Engine verification

Who: The developer.\
Command: `sudo python3 -B -m gideon engine verify` from the proposal checkout.\
Failure: Any refusing row or nonzero exit calls for `docs/runbooks/model-upgrade.md` §12; do not release the new engine to users.

Read every row: `preconditions`, `sequence-cap`, `needle-32k`, `needle-128k`, `needle-256k`, `structured`, `plan`, `smoke`, each `frontend-<id>` case, `embed-vectors`, `embed-throughput`, `embed-latency`, `rerank-2-triple`, `rerank-2-flags`, `rerank-2-latency`, `rerank-2-throughput`, and `audit`. A generator pin change requires a fresh reading of the plan case's sub-query count, and a failing `plan` row that consistently reports a different count requires a replacement case under a new id, as described in [the plan case's reading procedure](../../eval/engine-verify/README.md#plan-case). The three embedding rows prove the embedding server's pin: its vectors have the lock's width, and the batch's throughput and one query's latency are recorded. The four reranker rows prove the reranker's pin: it scores the sample's passage above its distractor, its running flags are the lock's, and one pair's latency and a batch's throughput are recorded. A profile that pins no reranker prints one `rerank-2` row reading `skipped` in their place. The command continues after an individual check fails; all rows must be ok, and the command must exit zero. The `audit` row confirms the `engine_verify` event was kept. A no-GPU `skipped` row does not prove a model revision.

## 8. The decision run

Who: The developer.\
Command: `sudo python3 -B -m gideon eval run --slice guardrails --decision --against <run id>` from the proposal checkout.\
Failure: A nonzero exit, including a partial run, calls for `docs/runbooks/model-upgrade.md` §12.

Start the command in a detached session inside the announced weekend span; keep its output and exit status. The latest sensible start is the window's end less the last recorded decision run's length, about a day to begin with and corrected by each run's record. The command refuses a start outside the decision window and names the next opening and its fix.

The nightly timer remains stopped throughout, the silence of section 4 covering the nights it misses; a nightly left armed would take the engine lock as soon as it became free and could hold it until the night's end. A plain `sudo python3 -B -m gideon eval run --slice general-smoke` can run before or after the decision run. Both take that lock, which prevents them from running alongside each other.

The `record` row, `run <run id> recorded (…)`, supplies the decision run's id. The `gate` row and command exit code decide: zero requires the zero-tolerance bounds on **every** repeat, no regression against the reference, a paired verdict other than `loses`, and a complete run. `undecided` passes this gate. A run cut off at the window's end is recorded as partial and fails even if completed repeats passed.

The judge readings at this stage come from the incoming model and set no separate gate. The cross-judge in `docs/runbooks/model-upgrade.md` §9 uses a different judge to grade the incoming model's kept synthesis answers.

## 9. The cross-judge

Who: The developer.\
Command: For the home form, use the installed cross-judge wrapper in step 3. For the path form, run `gideon eval cross-judge --run "<run id>" --kept "<kept file>" --judge "<repository>"` from the install directory when its release is at or above the kept run's release and it reads the kept file's format. Step 3 gives the form for a separate checkout.\
Failure: Keep the bump waiting if a step fails. A cross-judge fails when the run does not complete.

After the decision run, use this sequence for the incoming model's first release. The sequence adds two generator recreates and one more verification of the incoming engine within the announced weekend span. For the path form, the installed command runs the checkout at the outgoing tag, so that tag must carry `eval cross-judge`, read the kept-file format the proposal checkout writes, and be at or above the kept run's release. An older tree cannot tell when the source run's grades are over a different text. A checkout ahead of its last tag reports that tag's version, so for a kept run from such a checkout, at or above its release means a later tag or a checkout that contains the proposal checkout's commits. The proposal checkout writes format 3.

On the build box, read the installed session wrapper names with `sudo -l`. In sections 9 and 10 replace `<prefix>` with the common part of the names in `/usr/local/sbin/` up to and including the hyphen before `eval-run`. Use the same prefix for the sibling and panel commands. The cross-judge wrapper uses the installed release's model pins. Check both judge and generator pins before step 1. If grading or regrading requires a separate checkout, choose the path form for the whole sequence.

For the path form, before step 1, run `gideon --version` from the install directory. Compare the installed release with the release whose note introduces kept-file format 3 and with the proposal checkout's release. If the installed release predates either, locate the compatible checkout for step 3 before starting the kept run, so the outgoing judge can grade the file when the run finishes.

1. When the installed release pins the incoming model being served, keep its synthesis answers on the build box with `sudo "/usr/local/sbin/<prefix>eval-run" --slice research-qa-synthesis --keep`. For a candidate on the CI sibling, use `sudo "/usr/local/sbin/<prefix>ci-eval-run" --worktree "<path>" --slice research-qa-synthesis --kind candidate --keep`. Bare `--keep` saves the answers and set in the root-only home by run ID. If the incoming model runs from the proposal checkout on the production stack, keep by path with `sudo python3 -B -m gideon eval run --slice research-qa-synthesis --keep "<kept file>"`. Name a new file by its absolute path, in an existing directory outside backup roots, the install directory, and every checkout. The `keep` row gives the file's line count and SHA-256, which the run records. Take the run ID from the `record` row. A failing `keep` row leaves the run recorded without a pin and writes no file. Repeat the run, choosing a fresh path if using the path form.
2. Return to the outgoing model from the install directory using the three commands in `docs/runbooks/model-upgrade.md` §12. For this intermediate return, apply's `timers` row names the nightly timer as stopped with its resume command; do not resume it. Before engine verification, run `sudo systemctl stop gideon-eval-nightly.timer` if the timer is active, and check that `systemctl is-active gideon-eval-nightly.service` reports `inactive`. If the service is active, wait for it to finish, so no nightly run claims the engine during cross-judging.
3. For answers kept in the home, use `sudo "/usr/local/sbin/<prefix>eval-cross-judge" --run "<run id>" --judge "<repository>"` when the installed release pins the running judge and can read the run. Give the repository as owner/name. For answers kept by path, when the install directory reads format 3 and is at or above the kept run's release, run `gideon eval cross-judge --run "<run id>" --kept "<kept file>" --judge "<repository>"` from there. Name the incoming synthesis run and the outgoing judge's repository. If the outgoing tag predates format 3 or the kept run's release, use a checkout at or above the kept run's release that reads format 3 and whose `models.lock` pins the outgoing judge. The outgoing model usually belongs to the same family as the incoming model, so its grades give a weaker check on self-preference than grades from another family. If you also serve another family's judge, use a comparison checkout at or above the kept run's release that reads format 3 and pins that judge, and keep both recorded runs. For either separate checkout, run `sudo python3 -B -m gideon eval cross-judge --run "<run id>" --kept "<kept file>" --judge "<repository>"` from that checkout and name the repository of its judge. The command checks the checkout's pin against the running judge.
4. Restore the incoming model from the proposal checkout with `sudo python3 -B -m gideon apply`. After it succeeds, its `timers` row again names the nightly timer as stopped; run `sudo systemctl stop gideon-eval-nightly.timer` if the timer is active, and confirm that `systemctl is-active gideon-eval-nightly.service` reports `inactive`. If it is active, wait for its run to finish. From the proposal checkout, verify the restored engine with `sudo python3 -B -m gideon engine verify`. The timer stays stopped until `docs/runbooks/model-upgrade.md` §11 starts it after the closing upgrade.

The incoming model's own grades provide one side of the comparison printed by the cross-judge command. The developer reads both sets of grades and the comparison. They set no release gate.

## 10. The synthesis panel

Who: An attorney grades answers or judges claims. A CSA builds each packet and takes in the completed files.\
Command: Use the build box's wrappers for a run kept in the home or the checkout commands on the GPU host for a run kept by path.\
Failure: Stop on a refusal or nonzero exit and follow its fix. Keep the bump waiting for the developer's decision with the panel record in hand.

Hold a sitting for each release that changes Research behavior, the judge, or the evidence Research uses. Repeat the audit periodically between such releases. The developer approves the reader request and its cost before the CSA sends it.

For a counted sitting, use the synthesis run that kept its answers in `docs/runbooks/model-upgrade.md` §9, step 1, which recorded their file pin. Use the run ID, the approved reader's role ID and sample counts, and an integer seed. For the path form, keep the answers file and the empty output directory outside the checkout.

The build box's packet builder reads the run's own set from the root-only home. Only the path form needs a checkout with the run's evaluation set. While the run's release is installed, that checkout is the install directory. After an upgrade that moved the set, use a checkout of the run's tag. The builder reads each drawn case's gold passage from that set and refuses a counted build whose set differs from the run's. A rehearsal still builds and reports that the set differs.

```sh
sudo python3 -B -m tools.panel.packets "<kept file>" --run "<run id>" \
  --reader "<role id>" --random "<random count>" --enriched "<enriched count>" \
  --seed "<seed>" --out "<output directory>"
```

For a run kept in the home, use this form on the build box.

```sh
sudo "/usr/local/sbin/<prefix>panel-packets" --run "<run id>" \
  --reader "<role id>" --random "<random count>" --enriched "<enriched count>" \
  --seed "<seed>"
```

For the path form, keep `manifest.json` and give the attorney `packet.html`. For a run kept in the home, save the full packet digest from the `write` row for each reader. The builder prints the manifest last. Give the run ID and full digest to a person with root. That person sends the attorney only `packet.html` from `kept/<run id>/packets/<digest>/` under the session wrappers' state directory.

When the approved request asks for a second reader, build that attorney's packet from the first packet's manifest and the same kept file before closing the kept file. The builder draws the requested count from the first packet's random part by the second seed, and keeps each item's arm and content. Use a different attorney's role ID. Pass `--rehearsal` only when the first packet is a rehearsal. Send both packets together.

```sh
sudo python3 -B -m tools.panel.packets "<kept file>" --first "<first output directory>/manifest.json" \
  --reader "<second role id>" --random "<second count>" --seed "<second seed>" --out "<second output directory>"
```

For a run kept in the home, use this form on the build box.

```sh
sudo "/usr/local/sbin/<prefix>panel-packets" --run "<run id>" --first-packet "<first packet digest>" \
  --reader "<second role id>" --random "<second count>" --seed "<second seed>"
```

After the packets are built and before the kept file is closed, regrade the kept answers twice with the generator that wrote them, once at the shipped settings and once sampling every grading. For the path form, run both from a checkout whose `models.lock` pins that generator while it is served: the proposal checkout during a bump, or the install directory when the kept run's model is the installed one. Use two different nonzero seeds and write both on the approved request.

```sh
sudo python3 -B -m gideon eval cross-judge --self-agreement shipped --seed "<first seed>" \
  --run "<run id>" --kept "<kept file>" --judge "<repository>"
sudo python3 -B -m gideon eval cross-judge --self-agreement sampled --seed "<second seed>" \
  --run "<run id>" --kept "<kept file>" --judge "<repository>"
```

For answers in the home, use these wrappers while the installed release pins the running generator.

```sh
sudo "/usr/local/sbin/<prefix>eval-cross-judge" --self-agreement shipped --seed "<first seed>" \
  --run "<run id>" --judge "<repository>"
sudo "/usr/local/sbin/<prefix>eval-cross-judge" --self-agreement sampled --seed "<second seed>" \
  --run "<run id>" --judge "<repository>"
```

Each regrade follows the quiet window and holds the engine lock, as the cross-judge does, and is recorded as its own run. A regrade cut off by the window is recorded as partial, and intake passes it over, so run that decoding again before taking in the grades.

The page works in a fixed order:

1. On an item that shows its reference, the attorney first checks the reference as holding or as wrong or incomplete. The check is against the case's gold passage, or against the answer's evidence where the case has none. The grade opens after the check.
2. About a third of the items hide the reference. The attorney grades those on their own reading of the question.
3. Freezing the grades shows the hidden references for their checks.
4. The attorney saves the frozen grades file, `panel-grades-frozen.txt`, and confirms the save to see the judge's grade and reason.
5. The attorney chooses one reason code for each item where the grades disagree, then saves the completed grades file, `panel-grades.txt`, and returns it.

Take in the completed file with its matching manifest. Intake refuses the frozen file while a code is owed. It also refuses a packet built before this release's packet format; rebuild such a packet. Take in the first reader's file first. Intake refuses a second reader's file until the first packet's sitting is recorded; that refusal writes nothing.

```sh
sudo python3 -B -m tools.panel.intake "<output directory>/manifest.json" "<grades file>"
```

On the build box, redirect the reader's completed file using that reader's full digest.

```sh
sudo "/usr/local/sbin/<prefix>panel-intake" --packet "<packet digest>" < "<grades file>"
```

Check that intake reads back the recorded grades and reports M18. For each part, intake also lists the references marked wrong or incomplete by case ID, separating gold from evidence checks. It counts disagreements by reference arm and reports each reason code's count. Nothing reads these figures. A later sitting for the same release replaces the earlier sitting's figure on the Evaluation board. To try the kit, add `--rehearsal` to both commands. Rehearsal grades never count toward M18.

After the M18 line, intake prints the judge's self-agreement for each decoding. For the random part, it prints the share of items whose regraded grade falls on the same side of M18's cut as the judge grade in the packet, with its 95 % Wilson interval, the regrade's failures, and the first eight characters of the regrade's run ID. The failure-enriched part's share follows on its own line without an interval, because that part was drawn from the judge's own low grades and estimates no rate. A decoding with no complete regrade prints `not measured`. Read beside M18, a judge that disagrees with itself nearly as often as with the attorney shows that M18 measures the judge's noise as much as its bias. Nothing reads these lines. Intake refuses, before writing, a regrade that lacks one of the packet's items, so regrade over the sitting's own kept file.

A second reader's intake records the grades as a second-reader sitting paired to the first packet. It prints the two readers' agreement on M18's cut: the disagreements with their 95 % Wilson interval, the quadratic-weighted κ, and a 4×4 table with the first reader by rows. It then prints the second reader's random part against the judge. It prints no M18 line, and a second reader's grades never enter M18 or replace a sitting. Nothing reads the agreement.

### Claims audit

A claims packet needs a kept file written by this release or a later one because format 3 carries the claim texts, their grading results, and the passages' attribution headings. Use the recorded synthesis run. For the path form, give the claims packet its own empty output directory outside the checkout.

```sh
sudo python3 -B -m tools.panel.packets "<kept file>" --claims --run "<run id>" \
  --reader "<role id>" --random "<random count>" --enriched "<enriched count>" \
  --seed "<seed>" --out "<claims output directory>"
```

For a run kept in the home, use this form on the build box.

```sh
sudo "/usr/local/sbin/<prefix>panel-packets" --claims --run "<run id>" \
  --reader "<role id>" --random "<random count>" --enriched "<enriched count>" \
  --seed "<seed>"
```

The builder draws the random part first. It fills the failure-enriched part from the remaining claims the judge called unsupported, so that part may be smaller than requested. Check the drawn counts before sending the page. For the path form, keep `manifest.json` and give the attorney `packet.html`. On the build box, save the claims digest and have a person with root send that packet's page as above.

1. The attorney decides whether the supplied passages support each claim, using the displayed passages alone.
2. Freezing locks every verdict and downloads `panel-verdicts.txt`.
3. The attorney saves the file and confirms the save to reveal the judge's verdicts. The saved file holds the frozen verdicts, so the attorney returns that file to the CSA.

Take in the saved verdicts with the claims manifest so intake can match each verdict to its packet item and the recorded judge verdict.

```sh
sudo python3 -B -m tools.panel.intake "<claims output directory>/manifest.json" "<verdicts file>"
```

For the home form, redirect the saved verdicts on standard input.

```sh
sudo "/usr/local/sbin/<prefix>panel-intake" --packet "<claims packet digest>" < "<verdicts file>"
```

Check the read-back row and the audit summary. The summary starts with the eligible claims, how many the judge called unsupported, and how many eligible claims the kept file omitted. For each part it lists the item and disagreement counts, then a two-by-two table with the reader's verdict by row and the judge's by column. `claim-disagreement@1` reports the random part's disagreeing share with its 95 % Wilson interval. The failure-enriched share follows without an interval because the draw selects from the judge's own unsupported verdicts. A part with no items reads `not measurable`.

Pass `--rehearsal` to the build and intake together for a trial whose verdicts are excluded from the audit. Add `--dry-run` at intake to check the file and record holds and see the proposed summary before recording a sitting.

Build every requested packet, including the second reader's packet and the claims packet, before closing the kept file, because the builders need its text. Once every judge has graded the answers and both regrades are recorded, close the run. For a run kept in the home, run `sudo "/usr/local/sbin/<prefix>eval-cross-judge" --close --run "<run id>"`. Check the counts of removed sets, pages and manifests and the count of manifests left. Close removes the answers and set copy and all pages. It removes the manifests of recorded sittings and keeps the rest for intake. After close, intake removes its manifest once it confirms the write. A dry run leaves it in place. If intake reports a held lock or a recorded manifest remains, repeat the close after the other command finishes. For the path form, remove the kept file with `gideon eval cross-judge --close --run "<run id>" --kept "<kept file>"` from an install directory that reads format 3. If the install directory predates format 3, run `sudo python3 -B -m gideon eval cross-judge --close --run "<run id>" --kept "<kept file>"` from the proposal checkout, because the close parses the file before checking its recorded pin and removing it.

## 11. Merge and tag

Who: The developer merges and tags; the CSAs coordinate the closing window and receiving offices.\
Command: From the proposal checkout at the tag, `sudo python3 -B -m gideon render --diff`; then from the install directory, `gideon upgrade <tag>`.\
Failure: A moved proposal revision voids its proof; a red upgrade follows `docs/runbooks/install-upgrade.md` §3.

Confirm that the pull request still names the exact revision and commit measured. The pin watch may refresh an untouched proposal branch at its next scheduled run; if it moved, prove the new revision before merging. Close the proof, merge, and tag within the same weekend. A person performs both actions. Use the generated bumped-pins section in the release note.

Move the separate checkout to the new tag, then run the preview there. Read its `Services apply would recreate:` row **at the tag**: it must not name `gideon-generator`. A row naming the engine says the tag would serve something other than the measured revision; stop for the developer's ruling. The install directory still holds the outgoing pin, so its preview is not the closing preview.

Confirm `gideon-eval-nightly.service` is inactive before upgrading from the install directory, as in `docs/runbooks/install-upgrade.md` §2. Read the upgrade's `recreate` and `start` rows for `gideon-api`, `gideon-worker`, `gideon-parse-1`, `gideon-parse-2`, and `gideon-egress`, which move from mounting the proposal checkout to mounting the install directory. The tag preview runs from the proposal checkout and cannot show that mount change. The rendered units again name the install directory, and the upgrade's `timers` row names the nightly timer as stopped with its resume command. Once the upgrade passes, start it with `sudo systemctl start gideon-eval-nightly.timer` and confirm `systemctl is-active gideon-eval-nightly.timer` reports `active`. A receiving office takes the model with `upgrade <tag>` in its own announced window; its `engine-verify` stage is the gate there, with no decision run repeated.

The decision run covers General's guardrail cases alone, so the new model is not settled by the tag. Read one complete nightly run at the new release on the build box, because the nightly runs every gated suite, the Legal chat's among them. Then check each setting and each instruction that was chosen for the outgoing model, such as its sampling values, against the new one. A change of the engine's version, the thinking setting, the sampling, or either chat's instruction is followed by the same two checks.

## 12. Returning to the outgoing model

Before the closing upgrade, a failure after the swap returns the build box to its outgoing tag. Read `systemctl is-active gideon-eval-nightly.service`; wait if it is active. Likewise, if a command names an engine-lock holder, wait for that run to finish. Do not stop a run in flight.

From the install directory, run:

```sh
gideon render --diff
gideon apply
gideon engine verify
```

The preview's `Services apply would recreate:` row should name exactly `gideon-generator`, `gideon-api`, `gideon-worker`, `gideon-parse-1`, `gideon-parse-2`, and `gideon-egress`. The generator's Compose command changes to the outgoing `--revision`. The API, worker, parse, and egress services each switch their read-only mount of the `gideon` package back to the install directory. Apply's `models` stage can reuse the outgoing files because the pull record retains the previous complete set. Check the actual stage result. A refusal includes its fix. Apply's `timers` row names the stopped nightly timer and its resume command. When this return closes the swap, start it once `engine verify` passes with `sudo systemctl start gideon-eval-nightly.timer` and confirm `systemctl is-active gideon-eval-nightly.timer` reports `active`; `docs/runbooks/model-upgrade.md` §9's intermediate return leaves it stopped. The first banner sync after apply removes the model-under-test announcement described in `docs/runbooks/model-upgrade.md` §4. Keep the proposal open and add one comment naming the failed step, run ID, and figures, without prompts or answers. Remove the separate checkout only after the rendered units again name the install directory.

## 13. The record

Keep the decision run's ID and verdict from its recorded row, each cross-judge run's ID, the `engine_verify` event, the pull request's comments recording the applied commit and any failure by ID and figures, and the release note. Record IDs, classes, counts, and figures only; do not put prompts or answers in a pull request comment or operational record.

## 14. A blind reading of two generators' kept answers

Who: The developer keeps both runs. A CSA with root builds and distributes the pages and takes in the marks. Attorneys or CSAs read the pairs.\
Command: Run the builder and intake from the checkout on the GPU host.\
Failure: Stop on a refusal, follow the printed fix and check the run IDs and file pins before retrying.

Report the counts to the developer. The reading decides nothing about the upgrade.

1. While the incumbent is serving, run `sudo python3 -B -m gideon eval run --slice research-qa-synthesis --keep "<incumbent kept file>"` from the checkout that pins it. While the candidate is serving, run `sudo python3 -B -m gideon eval run --slice research-qa-synthesis --keep "<candidate kept file>"` from the proposal checkout. Use the same evaluation set and stack for both. Give each run a new absolute file path outside every checkout, the install directory and backup roots. Save each `record` run ID with its `keep` line count and SHA-256. Reuse a matching pinned run if its file is still open.

2. Build once per reader with `sudo python3 -B -m tools.pairs.packets --incumbent "<incumbent kept file>" --candidate "<candidate kept file>" --reader "<role id>" --seed "<seed>" --out "<output directory>" --key "<key directory>/key.json"`. Use the same integer seed for everyone. To limit the sitting, add the same positive `--pairs <n>` each time. Readers get the same cases with order and sides drawn for their role IDs. Give each reader an empty output directory outside the checkout and a fresh key path in a separate, root-owned directory of mode `0700` outside the checkout.

3. The CSA sends each reader **only** their `packet.html`. Keep the order key at `<key directory>/key.json` under root's control. It identifies the generator on each side. The reader opens the page offline, marks every cited point, chooses a preference for each pair and gives a reason for every preference except "About the same". Have the reader return the downloaded `pairs-<reader>-<prefix>.txt` privately to the CSA.

4. Check the returned file against that reader's key with `sudo python3 -B -m tools.pairs.intake "<key directory>/key.json" "<marks file>" --record "<marks record>" --dry-run`. If the proposed counts check out, run `sudo python3 -B -m tools.pairs.intake "<key directory>/key.json" "<marks file>" --record "<marks record>"`. Use one marks record for all readers. Report preferences, reasons, side A share and points wrong by reader and pooled, with agreement over shared pairs. For a rehearsal, add `--rehearsal` to the build and both intake commands. The summary excludes rehearsal marks from every reading.

5. Close both kept files after the last build and once any judges and regrades using them are done. The intake needs only the key and marks, so closing can proceed while readers work. From an install directory that reads format 3, run `gideon eval cross-judge --close --run "<incumbent run id>" --kept "<incumbent kept file>"` and then `gideon eval cross-judge --close --run "<candidate run id>" --kept "<candidate kept file>"`. If the install directory predates format 3, use the proposal checkout form in section 10 for each run.
