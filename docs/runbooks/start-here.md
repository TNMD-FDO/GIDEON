# Start here

Each item gives a command, when there is one, and the runbook section with its steps. After provision, every command, such as `gideon status`, runs as root from any directory. `sudo` asks for the password at most once a sitting, with the office's policy determining how often. Before provision's `gideon-command` step, run `sudo python3 -m gideon status` from `/opt/gideon` instead. An item says when its result goes to the developer.

## 1. Every day

- Nothing needs starting unless an email arrives. The timers handle nightly backup and push, Saturday drill, quarterly off-box re-hash, reconcile, nightly eval, the nightly retention sweep, and Monday's upstream watch; `systemctl list-timers 'gideon-*'` shows them. [docs/runbooks/backup-restore.md §1](backup-restore.md)

## 2. An email arrived

- When a page with subject `[GIDEON <office>] FIRING: <rule>` arrives, run `gideon status`, then follow the rule's row. [docs/runbooks/observability.md §4](observability.md)
- `Upstream watch notice` pages only the maintaining office. Run `gideon proposals` to see what to cut. Receiving offices owe nothing. The release ships the lockfile. [docs/runbooks/release-files.md §10](release-files.md)
- Planned restore or driver move: `window set --silence` per rule it trips; backup-target windows: by hand. [docs/runbooks/observability.md §5](observability.md)
- `Proposals waiting`: fired `gideon proposals` rows go to the developer for a ruling; rated answers to `gideon feedback review --reviewer <role-id>`. [docs/runbooks/observability.md §10](observability.md); [docs/runbooks/release-files.md §7](release-files.md); [docs/runbooks/feedback-review.md §2](feedback-review.md)
- A user's problem email: take IDs and no text; the maintaining office tells the developer urgent kinds that business day. [docs/runbooks/feedback-review.md §9](feedback-review.md)

## 3. Once a week

- Saturday's email with subject `[GIDEON <office>] Channel heartbeat` should arrive and asks nothing. If it does not, run `gideon status` (exit 2 means status could not check or the installed command itself refused), then `gideon alerts test`. Use Grafana's **Test** action on the `heartbeat` contact point. [docs/runbooks/observability.md §4](observability.md)
- On Mondays, the maintaining office sorts open pin-watch and Dependabot PRs on GitHub by the table, merges routine kinds when green, and leaves user-facing or proposal kinds for a release. [docs/runbooks/release-files.md §9](release-files.md)
- The maintaining office rebuilds a built-pin proposal on the box before merging. [docs/runbooks/built-images.md §2](built-images.md)
- A frontend or model bump goes to the developer for its proof and release decision. [docs/runbooks/model-upgrade.md §2](model-upgrade.md)

## 4. A review is waiting

- Run `gideon proposals` and read its `review`, `feedback`, and `guardrail` sections. [docs/runbooks/guardrail.md §3](guardrail.md)
- Run `gideon feedback review --reviewer <role-id>` and write candidate questions in your own words. [docs/runbooks/feedback-review.md §2](feedback-review.md); [docs/runbooks/feedback-review.md §5](feedback-review.md)
- When a reported refusal comes up in the queue, read it and rule on it within the office. [docs/runbooks/guardrail.md §3](guardrail.md)

## 5. Upgrade day

- Before the window, read the release note, record the window with `gideon window set --start "<start>" --end "<end>"`, and inform the supervisor. [docs/runbooks/install-upgrade.md §2](install-upgrade.md)
- In the window, run `gideon upgrade <tag>`. [docs/runbooks/install-upgrade.md §2](install-upgrade.md)
- If the new release is red or wrong, run `gideon upgrade --rollback`. [docs/runbooks/install-upgrade.md §3](install-upgrade.md)
- If a command refuses, follow its printed fix and the re-run guidance. [docs/runbooks/install-upgrade.md §4](install-upgrade.md)

## 6. Something looks wrong

- Start with `gideon status` and follow the reported rule; it also names any recorded maintenance window. Use `gideon logs <service>` for a service's lines. [docs/runbooks/observability.md §4](observability.md)
- [docs/runbooks/settings.md §1](settings.md) lists each setting's follow-ups. For network lists run `gideon host provision --only firewall` first. Run `gideon apply` after edits, then `gideon alerts test` for `alerts.*`. For a renewed certificate, run `gideon tls reload`. [docs/runbooks/install-upgrade.md §4](install-upgrade.md); [docs/runbooks/office-services-setup.md §4](office-services-setup.md)
- For backups by hand, run `gideon backup run`, `gideon backup push`, or `gideon backup drill`; read their rows. [docs/runbooks/backup-restore.md §3](backup-restore.md)
- To go back in time, run `gideon restore --from staging` or `gideon restore --from target`; for a cluster that does not answer, run `gideon restore --from staging --archive-end`. [docs/runbooks/backup-restore.md §4](backup-restore.md)
- The table gives a failure's cost in work lost and time to an answered turn. [docs/runbooks/backup-restore.md §7](backup-restore.md)
- After an engine or driver change, run `gideon engine verify`. [docs/runbooks/model-upgrade.md §7](model-upgrade.md)
- When `gideon upgrade <tag>` or `gideon preflight` refuses on `hardware-profile` naming GPU count or DRAM, the box is under its profile's floor. [docs/runbooks/install-upgrade.md §12](install-upgrade.md)
- When someone joins or leaves, change the directory group, then run `gideon users reconcile --now`. [docs/runbooks/office-services-setup.md §1](office-services-setup.md)
- Any command's refusal prints its fix; follow the refusal for that command. [docs/runbooks/install-upgrade.md §4](install-upgrade.md); [docs/runbooks/feedback-review.md §7](feedback-review.md)

## 7. Corpus work

- To see what the corpus holds, run `gideon index report`. To read a generation still building, name its id with `gideon index report <generation>`. [docs/runbooks/install-upgrade.md §1](install-upgrade.md)
- To serve a built generation, run `gideon index promote <generation>`, then `gideon backup run --full`. For a generation not yet promoted, run `gideon index retire <generation>`. To drop retired generations, run `gideon index gc`. See [docs/runbooks/install-upgrade.md §1](install-upgrade.md) and [docs/runbooks/release-files.md §10](release-files.md).

For everything else, run `gideon --help` and use the runbooks beside this card. To learn what one command does, read the [command reference](../commands.md).
