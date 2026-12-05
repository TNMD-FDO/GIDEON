# Upgrading a pinned model

This runbook takes a model revision proposed by the pin watch through an on-box proof, a merge by a person, and a release tag. The build box is the host declared through provisioning to make the acceptance VM, serve the release registry, and run the organisation's CI runner. Run the proof on the GPU build box whose site selects the affected hardware profile.

## 1. What this runbook decides

This sequence applies to the `generator` role when the pin watch finds that a model repository's default branch has moved past the pinned revision.

The supporting model `embed` has arrived too, and a proposal for it that moves any weight file's digest is a new embedding space, not a routine merge: the vectors already stored were made by the old weights, so it takes a new space id in `models.lock` and a new index generation built from it. The `embed` proposal's checks stay red until a person moves the id and the `embedding_space` block's `revision` together on the branch, recording that the new space has been judged.

The reranker `rerank-2` is the third watched model. A proposal for it moves no stored vector, since the reranker scores passages at each turn and stores nothing, so it needs no new space or generation. It does move the scores a Legal answer's passages are ordered by, and with them the floor below which the answer abstains, so the floor's tuning is read again before the merge.

The pull request changes the revision and its verified `files` record. The box changes only when an operator applies that tree or upgrades to its tag. Apply is the command that brings the running stack in line with the site file and verifies it.

On a no-GPU host this proof cannot run: `engine verify` reports `engine: ok — skipped — no-GPU host`.

An engine **image** bump takes its own maintenance window and the upgrade's `engine-verify` stage; follow `docs/runbooks/install-upgrade.md` §2. A move to a different model is a hardware-profile change and a minor release. There is no command here for serving a candidate different model.

## 2. The people and the rule

The developer reads the proposal, runs the proof, merges the pull request, and tags the release. The office's computer systems administrators (CSAs) announce the maintenance window; an attorney sits the synthesis panel when that step arrives. A person makes the merge and the tag; nothing automated merges or tags a model. Keep the proposal branch unmerged until every gate has passed. From the swap onward, a failure calls for the return in `docs/runbooks/model-upgrade.md` §12; leave the pull request open while the bump waits.

## 3. The proposal

Who: The developer.\
Command: `python3 -m tools.pinwatch.hub <repo> <revision>` from the proposal's revision.\
Failure: Keep the pull request open; the box has not moved.

Read the proposed revision, regenerated `files` block, hosted checks, and each research note the pull request lists against that revision. Reprint the block with the command above and compare its paths, sizes, and digests with the branch. If the role's pinned bytes change while a profile memory row names that role, re-judge and update that row on the branch, regenerate the render fixtures, and let the hosted checks pass before the box proof. A failed Hub read prints its fix; correct the repository or revision and retry.

## 4. The window

Who: The CSAs.\
Command: Record the weekend maintenance span with `gideon window set --start "<start>" --end "<end>"` and create the planned Grafana silences.\
Failure: If the announcement is late, move the swap to the next weekend.

From go-live, announce the span at least one working day ahead and inform the supervisor. It begins with the branch swap and ends with the closing apply, whether that is the tagged upgrade or the return. Say explicitly that the box will serve a model under test during that span. The frontend shows the model-under-test announcement at the first banner sync after the swap's apply. The announcement includes the window's end time while the recorded window is under way. The first sync after the closing apply or the return removes the announcement automatically. Tell any other project sharing the GPU host. Choose a weekend because the decision run is allowed only in its weekend window. Before the first user is on the box, no announcement is owed, but the same order applies.

Use `docs/runbooks/observability.md` §5 for the two planned silences: `Engine down` if the cold recreate may outlast its page period, and `Nightly run overdue` for the nightly runs deliberately skipped during the decision span. Let each silence expire at its planned end.

## 5. The comparand

Who: The developer.\
Command: `journalctl -u gideon-eval-nightly.service` to find the run id; if needed, `gideon eval run --slice guardrails` before the window.\
Failure: Without a complete recorded comparand, do not swap.

Before the swap, find a complete `guardrails` run under the outgoing model for the release's eval-set version. The nightly service's journal prints its `record` row, `run <run id> recorded (…)`; the Eval board also shows the newest run by suite and kind (`docs/runbooks/observability.md` §3). Record that id. If none qualifies, run the plain command on a night before the announced window and take the id from its `record` row. Check that the run is complete and recorded, not merely that its command exited.

## 6. The swap

Who: The developer on the GPU build box.\
Command: `sudo python3 -B -m gideon render --diff`, then `sudo python3 -B -m gideon apply` from the proposal checkout.\
Failure: Stop on an unexpected recreate row; a failed apply calls for `docs/runbooks/model-upgrade.md` §12.

Bring the box to its newest tag first. Fetch the proposal and make a separate checkout of its branch on the box. Keep the install directory at the outgoing tag, so that a failure after the swap can return the box to that tag from there. Confirm the proposal includes current `main`, and record the exact commit to be applied.

Begin before the nightly timer's 21:00 office hour, or after that night's run has ended. If `apply` refuses because an evaluation holds the engine lock, read the named holder and wait for it to finish. Do not stop a run in flight.

Run every Python command from the proposal checkout with `-B`, including the two commands above, so root leaves no bytecode cache there. The preview's `Services apply would recreate:` row must name exactly `gideon-generator` and `gideon-api`: the engine's Compose command contains the pinned `--revision`, and `gideon-api` has a read-only mount of the applying checkout. If the row names another service, upgrade the box to the newest tag and reassess before applying this branch.

The `models` stage of `apply` fetches and verifies the new files before `start` recreates the engine. Judge every stage by the command's exit code and its rows. The first banner sync after a successful apply raises the announcement described in `docs/runbooks/model-upgrade.md` §4. **After** a successful apply, stop `gideon-eval-nightly.timer` with `sudo systemctl stop gideon-eval-nightly.timer`, then confirm `systemctl is-active gideon-eval-nightly.service` reports `inactive`. Apply's `timers` stage enables and starts every rendered timer, so stopping this timer earlier would be undone. If the service is active, wait for its run to finish before continuing.

## 7. Engine verification

Who: The developer.\
Command: `sudo python3 -B -m gideon engine verify` from the proposal checkout.\
Failure: Any refusing row or nonzero exit calls for `docs/runbooks/model-upgrade.md` §12; do not release the new engine to users.

Read every row: `preconditions`, `sequence-cap`, `needle-32k`, `needle-128k`, `needle-256k`, `structured`, `smoke`, each `frontend-<id>` case, `embed-vectors`, `embed-throughput`, `embed-latency`, `rerank-2-triple`, `rerank-2-flags`, `rerank-2-latency`, `rerank-2-throughput`, and `audit`. The three embedding rows prove the embedding server's pin: its vectors have the lock's width, and the batch's throughput and one query's latency are recorded. The four reranker rows prove the reranker's pin: it scores the sample's passage above its distractor, its running flags are the lock's, and one pair's latency and a batch's throughput are recorded. A profile that pins no reranker prints one `rerank-2` row reading `skipped` in their place. The command continues after an individual check fails; all rows must be ok, and the command must exit zero. The `audit` row confirms the `engine_verify` event was kept. A no-GPU `skipped` row does not prove a model revision.

## 8. The decision run

Who: The developer.\
Command: `sudo python3 -B -m gideon eval run --slice guardrails --decision --against <run id>` from the proposal checkout.\
Failure: A nonzero exit, including a partial run, calls for `docs/runbooks/model-upgrade.md` §12.

Start the command in a detached session inside the announced weekend span; keep its output and exit status. The latest sensible start is the window's end less the last recorded decision run's length, about a day to begin with and corrected by each run's record. The command refuses a start outside the decision window and names the next opening and its fix.

The nightly timer remains stopped throughout, the silence of section 4 covering the nights it misses; a nightly left armed would take the engine lock as soon as it became free and could hold it until the night's end. A plain `sudo python3 -B -m gideon eval run --slice general-smoke` can run before or after the decision run. Both take that lock, which prevents them from running alongside each other.

The `record` row, `run <run id> recorded (…)`, supplies the decision run's id. The `gate` row and command exit code decide: zero requires the zero-tolerance bounds on **every** repeat, no regression against the reference, a paired verdict other than `loses`, and a complete run. `undecided` passes this gate. A run cut off at the window's end is recorded as partial and fails even if completed repeats passed.

The judge readings are from the incoming model itself at this stage; treat them as reported readings, not an independent audit or a separate gate.

## 9. The cross-judge — arriving with Research

Who: The developer.\
Command: No command exists yet.\
Failure: Once this step exists, a failed cross-judge keeps the bump waiting.

The release that brings Research must add the outgoing model's grading of the incoming model's recorded answers on the incoming model's first release. Until that mechanism arrives, the readings in section 8 come from the incoming model and audit nothing.

## 10. The synthesis panel

Who: An attorney grades the packet. A CSA builds the packet and takes in the grades.\
Command: Run the packet builder and intake from the checkout on the GPU host.\
Failure: Stop on a refusal or nonzero exit and follow its fix. Keep the bump waiting for the developer's ruling with the panel record in hand.

Hold a sitting for each release that changes Research behavior, the judge, or the evidence Research uses. Repeat the audit periodically between such releases. The developer approves the reader request and its cost before the CSA sends it.

For a counted sitting, use a recorded synthesis run that kept its answers and recorded their file pin. The evaluation run option to keep answers is still pending. Use the run ID, the approved reader's role ID and sample counts, and an integer seed. Keep the answers file and the empty output directory outside the checkout.

```sh
sudo python3 -B -m tools.panel.packets "<kept file>" --run "<run id>" \
  --reader "<role id>" --random "<random count>" --enriched "<enriched count>" \
  --seed "<seed>" --out "<output directory>"
```

Keep `manifest.json` and give the attorney `packet.html`. The attorney grades each answer against its reference and evidence before seeing the judge's grade and reason. Finish freezes the grades, downloads `panel-grades.txt`, and then reveals the judge's reading. Take in the returned grades file with its matching manifest.

```sh
sudo python3 -B -m tools.panel.intake "<output directory>/manifest.json" "<grades file>"
```

Check that intake reads back the recorded grades and reports M18. A later sitting for the same release replaces the earlier sitting's figure on the Eval board. To try the kit, add `--rehearsal` to both commands. Rehearsal grades never count toward M18.

## 11. Merge and tag

Who: The developer merges and tags; the CSAs coordinate the closing window and receiving offices.\
Command: From the proposal checkout at the tag, `sudo python3 -B -m gideon render --diff`; then from the install directory, `gideon upgrade <tag>`.\
Failure: A moved proposal revision voids its proof; a red upgrade follows `docs/runbooks/install-upgrade.md` §3.

Confirm that the pull request still names the exact revision and commit measured. The pin watch may refresh an untouched proposal branch at its next scheduled run; if it moved, prove the new revision before merging. Close the proof, merge, and tag within the same weekend. A person performs both actions. Use the generated bumped-pins section in the release note.

Move the separate checkout to the new tag, then run the preview there. Read its `Services apply would recreate:` row **at the tag**: it must not name `gideon-generator`. A row naming the engine says the tag would serve something other than the measured revision; stop for the developer's ruling. The install directory still holds the outgoing pin, so its preview is not the closing preview.

Confirm `gideon-eval-nightly.service` is inactive before upgrading from the install directory, as in `docs/runbooks/install-upgrade.md` §2. Read the upgrade's `recreate` and `start` rows: `gideon-api` moves from the proposal checkout mount to the install directory mount, which the tag preview cannot show. The upgrade's `timers` stage re-enables the nightly timer, and the rendered units again name the install directory. A receiving office takes the model with `upgrade <tag>` in its own announced window; its `engine-verify` stage is the gate there, with no decision run repeated.

## 12. Returning to the outgoing model

Before the closing upgrade, a failure after the swap returns the build box to its outgoing tag. Read `systemctl is-active gideon-eval-nightly.service`; wait if it is active. Likewise, if a command names an engine-lock holder, wait for that run to finish. Do not stop a run in flight.

From the install directory, run:

```sh
gideon render --diff
gideon apply
gideon engine verify
```

The preview's `Services apply would recreate:` row should name `gideon-generator` and `gideon-api`. Apply's `models` stage can reuse the outgoing files: the pull record retains the previous complete set. Check the actual stage result; a refusal includes its fix. The closing `timers` stage resumes the nightly, and the first banner sync after apply removes the model-under-test announcement described in `docs/runbooks/model-upgrade.md` §4. Keep the proposal open and add one comment naming the failed step, run id, and figures, without prompts or answers. Remove the separate checkout only after the rendered units again name the install directory.

## 13. The record

Keep the decision run's id and verdict from its recorded row, the `engine_verify` event, the pull request's comments recording the applied commit and any failure by id and figures, and the release note. Record classes, counts, and figures only; do not put prompts or answers in a pull request comment or operational record.
