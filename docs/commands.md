# Command reference

This reference holds an entry for each `gideon` command and each build-box tool, explaining what it does and why, who runs it and when, and giving its command line and the runbook section with its steps. Running `gideon` alone on a terminal opens a numbered menu of where to start, which asks a command's values, shows the command in a panel, and runs it when confirmed. When the menu itself is styled, a command run from it draws the same progress line and closing panel it draws when typed, while the menu reads the command's plain lines on a separate channel to offer its next step. A menu opened without root from a source checkout runs each command through `sudo`, which closes that channel, so those commands print their plain text instead. The menu opens with the GIDEON wordmark and fits its layout to the window, so a window with room for a single list at 100 columns or wider also shows what each command does, a wide but short one arranges the list in two columns, and a small one gives up the wordmark before the list. One line above the prompt says whether an alert needs attention, and it waits at most three seconds for that answer, so the menu still opens when the alerts cannot be read. `gideon --plain` gives the plain numbered list on a terminal, and to a pipe `gideon` prints the same list without numbers and reads nothing.

## 1. The gideon command

Provisioning prepares the host and installs the `gideon` command through its `gideon-command` step, and the lines below use that installed form, `gideon <command>`, which runs as root from `/opt/gideon`. Before that step, the same command runs as `sudo python3 -m gideon <command>` from `/opt/gideon`. The installed `gideon` always runs the release in `/opt/gideon`, so another checkout's tree, such as a model upgrade's proposal checkout, runs as `sudo python3 -B -m gideon <command>` from that checkout. The `preflight.sh`, `install.sh`, and `upgrade.sh` scripts are thin entrypoints over the same CLI.

A command is named by a noun and then a verb, as in `gideon users reconcile` and `gideon alerts test`, so its name says first what it acts on and then what it does, and the commands that act on the same thing belong in one group. The noun is plural when it names a kind of thing the server holds many of, as `users`, `alerts`, and `models` do. A new command joins the group whose noun already describes what it acts on, and a new group is added only when no noun does, so the list stays short enough to read at a glance. A value the command cannot run without, such as the tag in `gideon upgrade <tag>`, is given by position rather than as an option, and a sensible default is preferred to another option, so the usual case is typed with none. Some commands that predate this pattern are a single word, such as `gideon apply` and `gideon status`. When a command is renamed, its old name keeps working as an alias for one release, because timers, scripts, and runbooks may still call it by that name.

A command's output takes one of two forms, chosen by where it goes. On a terminal, each result has a symbol and a word for its state, long text is wrapped to the window, and the command to run next stands out on its own line. In a pipe, a file, or the system journal, the same results are plain text, one line each, so a script or a search reads the same words every time. `gideon --plain <command>` prints that plain text on a terminal too, which suits a screen reader or a paste into a support ticket; the option goes before the command's name. Setting `NO_COLOR` to any non-empty value removes the colors and keeps the layout. The installed `gideon` passes `NO_COLOR` through `sudo`, while a command typed as `sudo python3 -m gideon` loses it there, because `sudo` drops the variable. If an office's `sudo` rules refuse to pass it, `gideon --plain <command>` still works, because plain text has no color to remove.

`gideon apply`, `gideon backup run`, `gideon backup push`, and `gideon backup drill` also show their progress on a terminal, because some of their stages run for minutes without printing anything. A line at the bottom names the stage under way, with a bar counting the stages finished and a clock that keeps moving while the stage works, and it is replaced by the stage's result when the stage ends. Each result then carries the time its stage took. The run closes with a panel that gives the outcome and the exit code. When a stage refuses, its own row says `refused, below`, and the panel holds the problem and its fix. A push prints a row for each old snapshot its `prune` stage removes while the stage is still working, so those rows appear above the line without a time, and the stage's closing row carries the time for the whole stage. A drill still tears down its scratch stack and writes its audit row after a stage refuses, so those two stages show their line and their rows, but the bar stays where the drill stopped and the panel names the stage that refused. In the plain form there is no progress line, time, or panel, and a refusal's problem and fix stay on the stage's own line. `gideon status` shows the same kind of progress line while it reads, and draws what it read in panels, which its own entry below describes.

`gideon upgrade <tag>` and `gideon upgrade --rollback` show the same line, times, and closing panel, and they add two things because each runs other commands inside its own stages. A ruled heading opens each group of stages, such as `Preflight`, `Pre-upgrade backup`, and `Apply <tag>`, so it stays clear which part of the work a result belongs to. The results of a command run inside a stage, such as the backup or the new release's `apply`, appear above the line without a time, while the line keeps naming the upgrade's own stage. An upgrade also runs preflight twice, first from the release it is leaving and then from the new one, and most of those checks pass. On a terminal the passing checks therefore fold into the stage's own line, which counts the checks by result and names `gideon preflight` as the command that lists them, while a check that warns or refuses is always shown in full. After a rollback that restored a backup set, the panel lists the commands still left to run. The plain form has no headings and keeps every check on its own line, and `gideon --plain upgrade <tag>` prints it on a terminal.

Applying brings the running stack into agreement with the site file and the release. The build box is the maintaining office's server, and the CI sibling, `gideon-ci`, is a separate project that uses production's engine through a relay.

### gideon preflight

Preflight rechecks provisioning and checks the directory, relay, backup target, certificates, ports, and disk before installation. A computer systems administrator (CSA) runs it before installation; install runs the same checks first.

After `backup-ssh`, the `backup-protected` row reads the protected copies, which are the target's own read-only point-in-time copies of the backup directory. The `ok` and `stale` readings both pass at preflight because both write attempts were refused. The row reports the newest protected snapshot's age without imposing an age limit. Preflight warns for `unset`, `no-copy`, and `unverified`, whose meanings are given under backup push below. If `backup-ssh` refused, it warns and makes no connection of its own. The `unreadable` and `writable` readings make preflight refuse. Configure the target as described in [docs/runbooks/office-services-setup.md §3](runbooks/office-services-setup.md).

**Command.** `gideon preflight`.\
**Steps.** [docs/runbooks/install-upgrade.md §1](runbooks/install-upgrade.md).

### gideon host provision

Host provision prepares the host. `--build-box` declares the build box, and `--no-gpu` declares a host without a GPU, a declaration every command after provision reads, so the driver and toolkit steps are skipped. A CSA runs provision before writing the site file and again afterwards; reboot after a `reboot-required` row, then repeat until every step reads `ok`. The read-only `roots-wall` row counts entries open to other accounts outside the permitted list under `/data` and `/etc/gideon`, naming only the managed directories.

**Command.** `gideon host provision [--no-gpu | --build-box]`.\
**Steps.** [docs/runbooks/install-upgrade.md §1](runbooks/install-upgrade.md).

### gideon render

Render produces the release's configuration, with `--diff` showing the changes before they are applied. A CSA or developer runs it when reviewing configuration changes; it needs root when run directly from a checkout.

**Command.** `gideon render [--diff]`.\
**Steps.** [docs/runbooks/model-upgrade.md §6](runbooks/model-upgrade.md).

### gideon apply

Apply brings the running stack into agreement with the site file and the release: it converges the stack, generates absent secrets, fetches the profile's models and the unserved ones, and verifies the services. A CSA runs it after editing `/etc/gideon/site.yaml`. It needs root, and it refuses while an evaluation holds the engine lock. An apply that recreates or finds down a service a user's turn passes through tells users that GIDEON is unavailable before it changes anything, and takes the announcement down when it exits. Apply adds the courts and case-law date to the Legal chat's description so users can see what Legal searches. Of the lockfiles the live `caselaw` generation names, apply uses the newest one in this checkout on the hardware profile's corpus line. If there is no live generation or no matching lockfile, Legal keeps its fixed description. Apply's stores step creates the first upload index and vector collection and refuses to replace an existing one with a different layout. When a release changes the layout or embedding space, the `stores` row says `filling` while work remains. It names the generation to retry with `gideon index promote <generation>`. It says `switched` when the release's generation takes over after the checks pass. Its verify step checks that the turn's readers can read every served generation in both stores, and names `gideon index reseed` when the lexical store's reader cannot.

Apply checks both stores against the restored document record before making a held `matters` generation live, and a failed check stops apply at `verify` while corpus research and General remain available.

The stores step also checks Postgres archiving and requires the backup repository's `aes-256-cbc` cipher. When the repository holds no backup, a successful apply prints `Next: gideon backup run --full` because the backup chain needs a full set. On a rebuilt server, place the repository passphrase before the first apply (docs/runbooks/backup-restore.md §5).

**Command.** `gideon apply`.\
**Steps.** [docs/runbooks/install-upgrade.md §4](runbooks/install-upgrade.md).

### gideon install

Install runs preflight, apply, user reconciliation, worker verification, engine verification, backup, and the restore drill, ending with the site's URL. A CSA runs it after preparing the host, site file, and supplied secrets; a repeat run takes an incremental backup and runs another drill.

**Command.** `gideon install`.\
**Steps.** [docs/runbooks/install-upgrade.md §1](runbooks/install-upgrade.md).

### gideon window set

Record a maintenance window with a start and an end in the office time zone. Use the command again with new times to move the current window. The frontend banner follows the recorded times within a minute. The command warns when the notice is shorter than one working day.

Repeat `--silence` for each alert rule the work would trigger. The command checks the titles against the rules provisioned on this server before it records the window. It refuses unknown titles, `Channel heartbeat`, `Conflicts-wall incident`, `Audit row unconfirmed`, or a missing, unreadable, or invalid rules file so the window is recorded only after the requested rules have been checked.

The `window` and `record` rows report the checks and the recorded event. On a move, `expire` rows report what happened to the previous window's active and pending silences. A `silence` row then reports each requested creation, giving the rule, end time in office time, and silence ID on success. If an expiry or creation fails, its row gives the cause and a fix, and the command exits 1 with the window record still in place.

**Command.** `gideon window set --start "<YYYY-MM-DD HH:MM>" --end "<YYYY-MM-DD HH:MM>" [--silence "<rule title>"]…`.\
**Steps.** [docs/runbooks/install-upgrade.md §2](runbooks/install-upgrade.md) for recording the window and [docs/runbooks/observability.md §5](runbooks/observability.md) for silence lengths and recovery.

### gideon window withdraw

Withdraw the recorded maintenance window when the work is canceled or finishes early. The frontend clears its banner within a minute. The command refuses when there is no current window to withdraw.

The command expires the window's active and pending silences so their rules can send email again. If expiry fails, the withdrawal still stands and the failed `expire` row gives the old window key for manual recovery.

**Command.** `gideon window withdraw`.\
**Steps.** [docs/runbooks/install-upgrade.md §2](runbooks/install-upgrade.md) for the window and [docs/runbooks/observability.md §5](runbooks/observability.md) for silence recovery.

### gideon window show

Check the current maintenance window, including its times, whether it has started, and who recorded it. Use `--note` to print the one sentence to paste into the release note.

**Command.** `gideon window show [--note]`.\
**Steps.** [docs/runbooks/install-upgrade.md §2](runbooks/install-upgrade.md).

### gideon announcements sync

Bring the frontend's banner list into agreement with the current maintenance window, any running command's unavailability announcement, any model under test, and, while `retention.kept_turns` names an interval, the kept-turn announcement telling users that rating a Legal answer keeps it. A timer runs the command every minute. Run it by hand to refresh the list immediately after a change or restart.

The `keeping` row reports when copying can begin. The command records `on` only after it verifies the kept-turn notice in the frontend. It records `off` before it can remove the notice, so a failed write leaves the notice in place.

- `on since <UTC time>` gives the first whole second from which ratings qualify under the current notice. Changing the interval keeps that time.
- `off` means copying is off.
- `no record yet` means copying is off and the database table has yet to be created.
- `keeping: refuse` means banner verification succeeded but the command could not record the start of keeping. It exits 1 and prints a fix. The timer retries on its next firing.

**Command.** `gideon announcements sync`.\
**Steps.** [docs/runbooks/observability.md §1](runbooks/observability.md).

### gideon upgrade <tag>

Upgrade takes a mandatory full backup before checking out the release and running the new tree's commands. A CSA runs it against a clean install checkout; git runs as the checkout's owner. It tells users that GIDEON is unavailable before the checkout and takes the announcement down when it exits.

The first upgrade to encrypted database backups creates a new repository. Run `gideon backup run --full` after it succeeds to establish the new backup chain (docs/runbooks/backup-restore.md §9).

**Command.** `gideon upgrade <tag>`.\
**Steps.** [docs/runbooks/install-upgrade.md §2](runbooks/install-upgrade.md).

### gideon upgrade --rollback

Rollback restores the pre-upgrade backup and applies the previous release. A CSA runs it to return the data and product to their saved state. It tells users that GIDEON is unavailable before it stops the stack and takes the announcement down when it exits. Before a pending restore, its `render` stage writes the previous release's files so the repository path and cipher match the set. An interrupted rollback after checkout and before restore needs that render before the retry (docs/runbooks/backup-restore.md §6).

**Command.** `gideon upgrade --rollback [<tag>]`.\
**Steps.** [docs/runbooks/install-upgrade.md §3](runbooks/install-upgrade.md).

### gideon uninstall

Uninstall removes GIDEON's marked host state, keeping configuration and data unless `--purge` is passed. A CSA runs it when removing GIDEON, after announcing the maintenance window; both forms keep shared settings and prerequisites.

**Command.** `gideon uninstall [--purge]`.\
**Steps.** [docs/runbooks/install-upgrade.md §11](runbooks/install-upgrade.md).

### gideon status

Status shows firing alerts, office proposals, the recorded maintenance window, services, backups, TLS, free space on `/data`, and an estimate of how many more pages can be uploaded before search room runs out. It reads these figures without writing anything. The `unowned matters` line gives the count and shows the id, time unowned and office-time delete date for up to five matters, earliest date first. A held matter still counts and reads `held: would otherwise be deleted <date>`. On the build box, it adds the CI sibling's services, newest evaluation, and fired product proposals. A CSA runs it when an alert arrives or something looks wrong; it needs root when run directly from a checkout.

On a terminal, each part of the report is drawn as a panel once it has been read, while a line at the bottom names the part being read. The first two panels count what needs a person in their titles, so the state of the server can be read from the titles alone. A `×` marks a firing page and anything that failed or could not be read, a `!` marks something to act on, and a `·` marks a page that has been silenced, which is shown and not counted. A title with a `?` means that part could not be checked, so its count is not proof that nothing is wrong. Each fix stands under the row it belongs to, and the last line gives the result and the exit code. A window too narrow for a panel gets the plain lines instead, so nothing is lost.

With `--record`, status makes the same page read and prints nothing. It writes the count of firing pages that are not silenced to `/run/gideon-textfile/needs-attention.prom`, together with the time of the read, and the node exporter serves that file to Prometheus so the Overview can show the count. A timer runs this every minute. When Grafana's alert state cannot be read, the count is written as `-1` so that a broken read is never shown as all clear, and the run exits 2, which a failure that lasts long enough turns into a "Timer unit failed" page. The run exits 0 once the count is written, whatever the count, and 1 when the file cannot be written. The file holds the two numbers alone, with no alert's name or summary.

**Command.** `gideon status [--record]`.\
**Steps.** [docs/runbooks/observability.md §4](runbooks/observability.md).

### gideon alerts test

Alerts test sends one message through the page contact point and mail relay, recording an `alerts_test` row. A CSA runs it after installation or changes to the relay or `alerts.*` settings; it needs root and a converged stack.

**Command.** `gideon alerts test`.\
**Steps.** [docs/runbooks/observability.md §4](runbooks/observability.md).

### gideon tls reload

TLS reload picks up the renewed certificate and key after their files are replaced. A CSA runs it after completing the certificate renewal steps; it needs root when run directly from a checkout.
While `https_address` is set, the certificate must carry that address or the command refuses before recreating Caddy.

**Command.** `gideon tls reload`.\
**Steps.** [docs/runbooks/office-services-setup.md §4](runbooks/office-services-setup.md).

### gideon secrets rotate <name>

The command rotates a supported generated secret and converges its consumers. A CSA runs it with root access when a secret needs replacing. It takes the engine lock, except for `grafana_admin_password`, which recreates nothing.

It refuses `pgbackrest_repository_passphrase` because pgBackRest cannot re-key its repository. Changing that value requires a new repository and a full backup (docs/runbooks/backup-restore.md §9).

**Command.** `gideon secrets rotate <name>`.\
**Steps.** [docs/runbooks/install-upgrade.md §1](runbooks/install-upgrade.md).

### gideon users reconcile

Users reconcile reports which frontend roles need to change to match directory membership. With `--now`, it applies the changes, records each matter's owner and marks a matter unowned if its owner has left the users group or is missing from the frontend, and clears the mark when it sees the owner return or a new active owner after `gideon matters reassign`. A CSA runs it after directory membership changes; a timer runs it nightly. It needs root when run directly from a checkout.

**Command.** `gideon users reconcile [--now]`.\
**Steps.** [docs/runbooks/office-services-setup.md §1](runbooks/office-services-setup.md).

### gideon matters reassign

Matters reassign changes the owner of an unowned matter as soon as its checks pass. It keeps the matter's sharing and leaves each file with the account that uploaded it. A CSA runs it when the office has chosen a new owner for a matter listed by `gideon status`. It needs root when run directly from a checkout.

Use the new owner's sign-in address. The command requires a marked matter that still holds a file and an address that matches exactly one person's frontend account. It refuses the current owner, the emergency administrator and the account used for evaluations. The new owner must already have the `user` or `admin` role and still belong to the directory's users group. If the person has no frontend account yet, have them sign in once.

The command prints the matter id and both owner ids. Check them while the mark and delete date still stand. You can correct a wrong choice by running the command again before the next reconcile reads the new owner.

**Command.** `gideon matters reassign <matter-id> <address>`.\
**Steps.** The `Matter unowned` row in [docs/runbooks/observability.md §4](runbooks/observability.md#4-what-pages-and-what-to-do).

### gideon matters import

Matters import stores the files from a production folder and records their relative paths under an existing matter. Run it as root on the server. Use the matter's knowledge base id from its address in the frontend. Copy or mount the folder under `/data/import`, which only root can access. Give the folder a date and a two-digit number in the form `YYYY-MM-DD-NN`, such as `2099-01-12-01`. Once a matter claims a production name, another matter cannot use it.

Finish copying before you start the import. If you interrupt the walk, run the same command again to continue. A second run reads only paths that have no row yet. If a file's size or modification time has changed, the command counts it as changed and keeps the original row. To import a corrected copy, give the folder a new production name.

The closing counts group files by outcome and reason. Use `--list` to see the files marked `not read` or `--list all` to see every row. Both forms print the relative path, production name, outcome and reason in path order, separated by tabs, without a header. The output contains client file names, so run either form outside an agent session and protect any file you redirect it to.

The list shows the current state of each file. A later release will include the worker that reads imported files and adds them to the matter's search index. Until then, a newly stored file shows `waiting`. If someone has already uploaded the same bytes, the list can show their outcome now. A file shows `reading` while processing is under way, `read` when its text is ready but the file is outside this matter's index, and `searchable` when it is indexed for this matter.

A file marked `not read` carries a reason. A failed document shows the reason processing failed, and a withdrawn document shows `withdrawn`.

The walk records six reasons of its own. An `empty` file has no bytes, a `too-large` file exceeds 200 MiB, and a `link` is a symbolic link. The walk records `special` for a separate mount or a special file such as a named pipe. It records `unreadable` for a file or directory it cannot open or safely finish reading.

The reason `path` means the relative path exceeds 4,096 characters, contains a control character or line break, or has invalid UTF-8. The list escapes unsafe bytes and shortens long paths, so two entries can look alike.

**Command.** `gideon matters import <matter-id> <name> [--list [all]]`.

### gideon matters hold

A CSA runs this command as root when the office requests or releases a litigation hold. The hold covers the matter alone and prevents deletion by age. It remains until lifted, even if the matter loses its owner or changes hands. A user can still delete the knowledge base in the frontend. This release deletes no matters by age.

Use the knowledge base ID from its frontend address. GIDEON refuses an unknown ID, including a knowledge base awaiting its first file. Times show the office date and time to the minute.

**Command.** `gideon matters hold <kb-id>` prints `matter <kb-id>: held since <time>`. A repeat prints `matter <kb-id>: already held since <time>; nothing written`.

`gideon matters hold <kb-id> --lift` prints `matter <kb-id>: hold lifted, held since <time>` with the original start, or `matter <kb-id>: not held; nothing written`.

`gideon matters hold <kb-id> [--lift] --asked-by <role-id>` prints the same reply and records the requester's role ID, such as `CSA-1`, on a change. The ID is optional and serves only the audit log. GIDEON refuses names and `unknown-1`.

`gideon matters hold --list` prints `<kb-id> held since <time>` for each held matter, oldest hold first, or `no matter is held`.

**Steps.** [docs/runbooks/observability.md §4](runbooks/observability.md).

### gideon retention sweep

Retention sweep deletes chats idle past `retention.chats`, their named uploads, and feedback rows expired or left on swept chats through the frontend. If a user deletes a chat, its feedback rows go at the next sweep, and the feedback rows an account gave on its own chats go the same way when an administrator deletes the account, because deleting the account deletes its chats.

The `sessions` stage confirms that an expired or user-deleted chat is gone before it removes the chat's links to its files and deletes unshared uploads from the frontend. If another chat or a matter still holds a file, the file stays available there. The worker removes the deleted chat's search index points during the sweep or by the next run.

The `documents` stage removes an uploaded document's stored text and search passages and frees its search room once no chat, matter, archive, or frontend file holds it. A later release will remove the original bytes.

When the site file's `retention.kept_turns` names an interval (`60d`, `90d`, `180d`, or `1y`), the sweep starts with `capture`. Its row and the `kept_turns_capture` audit detail show `since`, the first eligible UTC epoch second after the kept-turn notice was verified, or `null` when keeping is off or the switch is unknown. The capture boundary is the later of the interval cutoff and `since`. The sweep copies a rated Legal turn only if the rating's last update (`updated_at`) falls on or after that boundary. This keeps earlier ratings out even when they fall inside the interval.

If the switch is missing or unreadable while keeping is enabled, capture fails and directs the operator to `gideon announcements sync`. The sweep copies nothing, holds Legal ratings, expires existing copies by the interval, and still drops a copy whose chat its user deleted.

The copy in GIDEON's database contains the question, answer, thumb and down reason. It omits the rater's identity. No read-only role can open the question or answer. The metrics role can read only ids, thumbs, reasons, times and review verdicts.

Before deleting chats, uploads or feedback, the sweep drops copies older than the capture boundary and copies whose users removed the rating or deleted the chat. A rating or chat deleted by the sweep itself keeps its copy. The sweep holds a Legal rating it could not confirm that night to avoid losing a missed copy. A Legal rating the copy cannot read is held only until it is more than seven days past its last change: the first sweep that reads it after that releases it to the sweep's own rules and counts it under `released` on the `capture` row. A rating last updated before `since` follows ordinary chat and feedback deletion rules once the sweep verifies that no copy remains. At `off`, the default, the sweep copies nothing and drops every copy. See [docs/runbooks/feedback-review.md §1](runbooks/feedback-review.md#1-what-is-kept-and-who-reads-it).

After `capture` and before `signin`, the `partitions` stage drops each whole month of operational records that ended at least 365 days before the run. It writes a `partition_drop` intent row when it selects months, and each drop writes its own `partition_dropped` row. A busy partition waits for the next sweep. The `archives` stage follows and removes rotated frontend audit files last written more than 365 days ago. When it selects files, it writes `audit_archives_sweep` and `audit_archives_swept` rows before and after the removal attempts. Both stages run even when the sign-in fails. A failed stage makes the command exit 1 even when the other stages succeed. A timer runs it nightly at 02:00 office time, and one run holds a lock so a second run started beside it refuses. Running it by hand needs root and a converged stack.

**Command.** `gideon retention sweep`.\
**Steps.** None in a runbook; the command prints its rows and each refusal's fix.

### gideon audit query

Audit query answers whether GIDEON touched a matter, a person, or a chat. It prints the audit log's rows for a knowledge base, a user, or a chat by id, each Research turn with who asked, the passages it returned, and how it ended, and never any text. For `matter_hold_set` and `matter_hold_lifted`, the text shows `asked_by=<role-id>` or `asked_by=-` when omitted. A CSA runs it as root when an office asks; several selectors must all match, and `--since` and `--until` bound the window in office time.

**Command.** `gideon audit query --kb <id> | --user <id> | --chat <id> [--since <time>] [--until <time>] [--json]`.\
**Steps.** [docs/runbooks/observability.md §6](runbooks/observability.md).

### gideon tables read

Tables read takes plain SQL on standard input and prints the results as CSV. It reads GIDEON's tables through a read-only role that cannot connect to the frontend database. Use `--set` to supply values for SQL variables and keep those values free of secrets because they appear in command arguments.

**Command.** `gideon tables read [--set NAME=VALUE]... < file.sql`.\
**Steps.** None in a runbook.

### gideon logs <name>…

Logs shows what GIDEON's services and scheduled jobs reported to the server's system journal. It reads the journal directly, so the lines are available even when Grafana is down. It needs root and writes nothing.

Give one or more Compose service names, such as `prometheus`, or systemd unit names without the `gideon-` prefix or the file suffix. For example, `backup` reads both the backup service and its timer. Use a full file name such as `gideon-backup.timer` to read just that unit, including one that an earlier release installed and the current release no longer provides. Full file names must begin with `gideon` and end in `.service` or `.timer`. Each line shows the server's local time with its UTC offset and millisecond precision, followed by the name you supplied and the message. Lines from several names appear together in journal order.

Use `--since` to start at a given time, `--follow` to keep printing new lines, or `--grep` to match a regular expression against messages. An all-lowercase pattern matches regardless of case. By default, the command reads the main stack and the server's units. Use `--stack ci` for CI sibling services on the build box or `--stack drill` for backup drill services on any GIDEON server.

**Command.** `gideon logs <name>… [--since <time>] [--follow] [--grep <pattern>] [--stack ci|drill]`.\
**Steps.** [docs/runbooks/observability.md §4](runbooks/observability.md).

### gideon registry mirror

Registry mirror pulls the release's images into the build box's loopback registry. The maintaining office's CSA runs it during installation or before building an image; it needs Docker access.

**Command.** `gideon registry mirror`.\
**Steps.** [docs/runbooks/install-upgrade.md §1](runbooks/install-upgrade.md).

### gideon models pull [<candidate>]

Models pull fetches and verifies the selected profile's model files and those of the unserved models, which GIDEON's services load themselves. Given a candidate, it adds that candidate's files. A CSA runs it to perform apply's model download separately; candidates are for the build box.

**Command.** `gideon models pull [<candidate>]`.\
**Steps.** [docs/runbooks/release-files.md §4](runbooks/release-files.md).

### gideon engine verify

Engine verify runs corpus-independent engine, frontend guardrail, Research answer, embedding, and reranker checks and records their results, including whether the engine returns a valid query plan. Eight Research cases use frozen evidence to check for complete answers that render the expected citation forms, leave no raw source tags, and agree with the recorded citation counts. A CSA or developer runs it after an engine or driver change. Install, upgrade, and rollback also run it. It refuses while an evaluation holds the engine lock.

**Command.** `gideon engine verify`.\
**Steps.** [docs/runbooks/model-upgrade.md §7](runbooks/model-upgrade.md).

### gideon worker verify

Worker verify enqueues a verification job and checks that the worker completes it. Install, upgrade, and rollback run this check automatically. A CSA can also run it with root access after apply has converged.

**Command.** `gideon worker verify`.\
**Steps.** None in a runbook; the command prints its rows and each refusal's fix.

### gideon backup run

Backup run creates a backup set, full on the first run or with `--full` and incremental between weekly full runs; a timer runs it nightly at 01:00 office time. A full run also snapshots the index stores, so take a full backup after promoting a production index generation.

**Command.** `gideon backup run [--full]`.\
**Steps.** [docs/runbooks/backup-restore.md §3](runbooks/backup-restore.md).

### gideon backup push

Backup push makes the off-server copy of a backup: it copies staging to the backup target, checks the off-server files, and prunes old snapshots. A timer runs it immediately after the nightly backup; a CSA also runs it by hand.

The stages run in the order `record`, `list`, `push`, `check`, `finalize`, `protected`, `audit`, and `prune`. The `protected` stage checks the target's own read-only point-in-time copies of the backup directory. It first makes sure an empty marker file stands in the live target directory, including when the optional `backup.target.protected_path` is unset.

The protected reading has seven states. With the key unset, `unset` passes and reports a marker write failure if one occurred. `ok` passes when the newest protected snapshot is at most 36 hours old and the login is refused both the creation of a probe and the removal of the marker from its copy. `stale` means both attempts were refused but that snapshot is older than 36 hours. `no-copy` means no copy holds a complete snapshot yet. `unverified` means creation was refused but the removal could not be tried because no copy holding the newest snapshot holds the marker. `unreadable` means the copies could not be read or a refusal could not be confirmed. `writable` means at least one attempt succeeded.

The last five states fail the stage. Because the night's snapshot is already final, audit and prune still run and the command exits 1 at the end. The `backup_push` row records the protected reading, and a failed scheduled push pages. The same reading runs with `--verify-all`.

**Command.** `gideon backup push [--verify-all]`.\
**Steps.** [docs/runbooks/backup-restore.md §3](runbooks/backup-restore.md).

### gideon backup drill

Backup drill restores the newest complete local set into a throwaway project to check the restored data and frontend. On a GPU host it puts the search indexes back and answers one fixed Legal question before tearing the project down. A timer runs it on the configured Saturday interval; a CSA also runs it to check a backup by hand, and install runs it too.

After a clean local teardown, the `protected` row reports a second restore when `backup.target.protected_path` is set. The drill reads every file of the newest complete snapshot through that path and restores its newest complete set into a fresh Postgres directory. It checks the files, table counts and object store without taking the engine lock because it serves no turn.

The protected pass succeeds with `ok` or `unset` (no path configured). It refuses with `unreadable` (cannot list the copies), `no-copy` (no complete snapshot), `stale` (older than 36 hours) or `failed` (a named check failed). Failed local teardown leaves it `not-run`. The command exits 0 only if the local drill, protected pass and audit write all pass. A failure exits 1. `gideon install` reports a failed protected pass and continues if the local drill and audit write passed. A new target may still be waiting for its first protected copy, so the local restore decides this installation step.

Use `--retry` to queue the scheduled drill if its last run was refused on the engine lock and neither the nightly evaluation nor a drill is running. On GPU hosts a timer checks this at 04:00 office time every day.

**Command.** `gideon backup drill [--retry]`.\
**Steps.** [docs/runbooks/backup-restore.md §3](runbooks/backup-restore.md).

### gideon restore --from staging|target

The restore command restores a local backup set or fetches and verifies a snapshot from the backup target before touching live state; a CSA runs it for recovery. Use `--at` for an instant, `--set` for a local label, or `--archive-end` for the archive's end. Restore holds the live `matters` generation in `building` until apply checks the search points against the restored record of uploads and removals, and a restore that stops partway leaves the same check for the next apply.

A set made before the repository cipher must be restored from the release its manifest records (docs/runbooks/backup-restore.md §9). For a ciphered set on a rebuilt server, the matching passphrase must be in place before the first apply so restore can open the repository (docs/runbooks/backup-restore.md §5).

**Command.** `gideon restore --from staging|target [--at <ISO-time> | --set <label> | --archive-end]`.\
**Steps.** [docs/runbooks/backup-restore.md §4](runbooks/backup-restore.md); for a rebuilt server, [docs/runbooks/backup-restore.md §5](runbooks/backup-restore.md).

### gideon corpus cut

Corpus cut writes and records a corpus lockfile pinning source files by path, digest, and size so a release installs those pinned bytes. A maintainer runs it when preparing a corpus release; an office's CSA uses `--base` with `--add-courts` to add courts from existing snapshots.

**Command.** `gideon corpus cut`; derived form: `gideon corpus cut --base <label> --add-courts <ids>`.\
**Steps.** [docs/runbooks/release-files.md §10](runbooks/release-files.md); for adding courts, [docs/runbooks/release-files.md §11](runbooks/release-files.md).

### gideon corpus watch

Corpus watch reads fetched sources' indexes and captured sources' recorded bindings to report when a cut is due without fetching corpus files. A weekly timer runs it on every server; a maintainer may also run it by hand.

**Command.** `gideon corpus watch`.\
**Steps.** [docs/runbooks/release-files.md §10](runbooks/release-files.md).

### gideon corpus install <label>

Corpus install fetches, verifies, records, stages, and ingests the pinned corpus, measures agreement, applies known overrulings, and builds generations whose inputs changed. Once that work succeeds, it marks the label installed, removes its work directory, and retains needed snapshots. It prints a promotion command for each generation in the `built` state. The new generation starts serving users only after promotion, so installing it leaves Legal's description unchanged. A CSA runs it after installation, with a passing smoke run over the sibling's sample before a production build.

**Command.** `gideon corpus install <label>`.\
**Steps.** [docs/runbooks/install-upgrade.md §1](runbooks/install-upgrade.md).

### gideon archive push

Archive push copies and checks pinned source snapshots, corpus lockfiles, and cached model revisions in the maintaining office's source archive so the files can be republished if an upstream disappears. The maintaining office's CSA runs it on the build box after a corpus cut or model pull; a timer also runs it weekly there.

**Command.** `gideon archive push`.\
**Steps.** [docs/runbooks/release-files.md §10](runbooks/release-files.md).

### gideon index build caselaw

Index build runs corpus install's indexing work directly: it clusters near-duplicate chunks, builds lexical indexes and vectors, materializes cited cases' risk states, and records the generation's build report. A CSA runs it; production needs a passing smoke run over the sibling's sample first. Use `--sample` to build the evaluation sample on the `gideon-ci` sibling, copying its selected documents' missing canonical case-law texts from production into the sibling's own case-law store before the indexing jobs. Once the guard admits a build, the build holds its projected room until it is built, fails, or is retired, and uploads count that room; a refusal names the generations and matters holding the room and what frees each.

**Command.** `gideon index build caselaw [--sample]`.\
**Steps.** [docs/runbooks/install-upgrade.md §1](runbooks/install-upgrade.md).

### gideon index report [<generation>]

Index report reads the record without writing anything: lockfiles, generation states, and per-court document counts by status and text source, plus anchor coverage, agreement, gates, and risk-state distribution. A generation fed by uploads shows `uploads` where a lockfile would stand and has no build report. For a building or built upload generation, the list and the named report show the last recorded fill check when available. The `fill:` line shows how many indexed bindings are complete, how many fills were requested, how many jobs remain, and when the check ran. It gives the first reason that applies: `busy` for another build, `room refused`, `deleted points`, `jobs outstanding or asked`, or `whole`. A CSA runs it after an install or build, including while a named generation is building; it needs root when run directly from a checkout.

**Command.** `gideon index report [<generation>]`.\
**Steps.** [docs/runbooks/install-upgrade.md §1](runbooks/install-upgrade.md).

### gideon index promote <generation>

Index promote runs the build gates for a corpus generation and serves it on a pass. After both stores point to the live production `caselaw` generation, the `coverage` row refreshes the courts and case-law date in Legal's description from that generation's lockfile. The same row runs when you promote the live generation again. If the row fails, the generation stays live and the command prints the backup directions and exits with status 1. Run `gideon apply` to write and verify the description.

For `matters`, a CSA names this release's generation to retry the fill check that `gideon apply` runs. If work remains, the `switch` row gives the counts and the next action and the command exits with status 1. Run the same command again after the jobs finish. A complete fill that fits the serving limit switches both store aliases without corpus gates. Rerun on the live generation to finish an interrupted switch. The previous generation's stores remain available for seven days for turns already in progress. Take a full backup after a production switch.

For `matters`, `--stack` selects the record, stores, and secrets (default `production`). A corpus name ending in `__sample` selects the CI sibling. An explicit stack must match the corpus name.

The timer runs `--unattended` for the release's `matters` generation. It exits 0 after a switch or when the live generation needs no work. It also exits 0 to wait for the next run if the unit names an older release, a lock is busy, a build or binding job is pending, or the fill needs another pass. It leaves restore checks and the first build to `gideon apply`. It exits 1 with a fix if you name a corpus generation, the generation or a store is missing, a fill failed, space is short, two checks went unfinished, a reseed remains unfinished, or a serving check or store operation fails. It never queues a failed fill again. After fixing the cause, run the command without `--unattended` to retry it.

**Command.** `gideon index promote <generation> [--unattended] [--stack production|ci]`.\
**Steps.** [docs/runbooks/install-upgrade.md §1](runbooks/install-upgrade.md).

### gideon index retire <generation>

Index retire marks a building, built, or failed generation as retired by name, leaving its stores for garbage collection. A CSA runs it to discard an unwanted build. A live generation retires when another takes its place. Run again to confirm retirement.

For `matters`, the command refuses the release's own generation in every state. A held generation can be retired only while another `matters` generation is live. If the collection has no live generation, first run `gideon index promote <generation>` with the release's name to finish its fill and switch. Then retire the held generation by name. Use `--stack ci` on both commands for the sibling. Here the flag selects the record for `matters` (default `production`). Corpus samples ending in `__sample` belong to CI and other corpus names to production. Run `gideon index gc` on the same stack to collect eligible generations.

**Command.** `gideon index retire <generation> [--stack production|ci]`.\
**Steps.** [docs/runbooks/release-files.md §10](runbooks/release-files.md).

### gideon index gc

Index gc keeps retired generations' records while dropping their indexes and vectors, immediately if unpromoted or after the seven-day hold if previously promoted: the hold lets a generation answer turns that read it before retirement. A CSA runs it after retirement; `--stack ci` selects the CI sibling.

**Command.** `gideon index gc [--stack ci]`.\
**Steps.** [docs/runbooks/release-files.md §10](runbooks/release-files.md).

### gideon index level

Index level checks the search points in OpenSearch and Qdrant against the documents recorded for each matter. A point is a searchable passage from a document. The command reads without writing or taking a lock. If the counts disagree, it reads again and reports differences that persist across both reads, so a job that finishes during the check can settle the difference.

On a server in use, schedule `--repair` for the [quiet window](#gideon-eval-run) because matter search is unavailable during repair. The command tries the backup lock and then the engine lock once each and releases them in reverse order. If either is busy, it refuses before changing the generation.

The repair holds the generation in `building` while it checks the points. It deletes points for removed documents from both stores and checks that none remain. If either store has too many points for a document, the repair clears that document's points from both stores. It marks these documents and those with missing points for indexing again. Once the generation is live, it requests the outstanding indexing and removal jobs. If interrupted, run the repair again to finish.

Both forms require root. The check exits 0 on agreement and 1 on a confirmed difference. A successful repair exits 0. Both forms exit 0 if the record has no generation to check, 1 if a step fails and 2 if run without root.

**Command.** `gideon index level [--repair]`.\
**Steps.** [docs/runbooks/backup-restore.md §4](runbooks/backup-restore.md).

### gideon index reseed

Index reseed loads the rendered users, roles, and mappings into OpenSearch by starting it on a fresh data directory and restoring a snapshot of its live indexes. Use it when apply reports that the turn reader cannot sign in or cannot read a served generation, or when a release note calls for a reseed. Use `--rollback` if an interrupted reseed leaves the old directory set aside.

**Command.** `gideon index reseed [--rollback]`.\
**Steps.** [Reseeding and rolling back the lexical store](runbooks/backup-restore.md#8-reseeding-the-lexical-store).

### gideon eval run

Eval run scores an evaluation set, compares per-case verdicts with the committed reference, and records the run and results with the gate's verdict as its exit code. A developer runs it with the system Python; a proposal's run uses `sudo python3 -B -m gideon eval run …` from the proposal checkout. Engine-reaching runs take the engine lock and obey their time window. Use `--width <n>` to set how many cases run at once in `guardrails` and `research-qa-*`, which default to four concurrent cases.

**Command.** `gideon eval run [--slice <name> …] [--width <n>] [--stack ci] [--decision --against <run-id>] [--challenger] [--force] [--set <dir>] [--kind manual|smoke|nightly|weekly-off|candidate] [--unsigned | --tuning] [--baseline off|plan-off|plan-on|rerank-off|floor-0|rescore-off] [--override KEY=VALUE]... [--thinking-budget <n>|off] [--sampling <id>] [--instruction <id>] [--keep [<file>]]`.\
**Steps.** For a model decision, [docs/runbooks/model-upgrade.md §8](runbooks/model-upgrade.md).

The quiet window covers weeknights 19:00 to 06:00 and Friday 19:00 to Monday 06:00 in the site's timezone. The account used for evaluation turns through the frontend is called the eval identity.

`extraction` scores the set's labelled exact objects. `judgments` sends each query to the Research service's `/turn` endpoint and scores the retrieved passages against attorneys' grades. A `judgments` run sends the checkout's effective `query_plan` on every `/turn` request, so the service plans by the same setting that decided whether the run reaches the engine, and its report and run record name the plan it sent. Research uses the selected stack's live index generation, unless `--generation <name>` names a built or live one, which is sent to the Research service by name. Use `--baseline off` to score the same queries with every model-driven stage off, `--baseline plan-off` to turn off only the query plan, or `--baseline plan-on` to turn on only the query plan. Use `--baseline rerank-off` to turn off both rerank stages and set the abstention floor to zero, which the turn requires with reranking off. Use `--baseline floor-0` to set the abstention floor to zero on its own. Use `--baseline rescore-off` to turn off only the dense search's rescore, which sends the vector store's int8 search without oversampling.

To score another arm, repeat `--override KEY=VALUE` for each retrieval setting it changes, such as `--override stage2_depth=80`; a value is read as JSON when it parses as JSON and as text otherwise. The overrides apply on top of a `--baseline` word's settings, so a key named twice, or set by both the word and an override, is refused, and so is a key the retrieval whitelist does not allow. The run checks the combined settings before it starts and records them with the configuration hash they must produce, and the report names the baseline word and the overridden keys but not their values, because the hash already tells two arms apart. Both flags are refused beside `--ranked`, `--thinking-budget`, or `--challenger`, and for a slice that does not call `/turn`. A run with the query plan on, whether by `plan-on` or by `--override query_plan=on`, reaches the engine, so it runs in the quiet window under the engine lock and `--force` applies to it. To score a saved ranked list, supply `--ranked <file>`, or `--ranked -` for standard input, and use `--generation <name>` to select the generation it came from. Without a name, a file run selects the same generation as `gold-drop` below.

The report gives nDCG@10, recall@50, and Hole@10. Coverage and input validity decide whether the run passes. The report lists graded passages the generation lacks under their graded text by query ID and excludes them from the figures. A failed Research request, an unresolved retrieved passage, or a ranked entry the generation does not hold fails the affected query and the run. The run records the generation and its corpus lockfile. With `--assessed <file>`, the report also shows the passages in each top ten that no attorney graded, the model's grade counts for them, and the model's disagreement with the attorneys' grades as a rate and Cohen's κ. The run records the assessment file's SHA-256, prompt, and model alongside the measures computed from the attorneys' grades. Each result also records the coordinates of its query's top ten retrieved passages, which `eval pair` reads.

`research-qa-retrieval` and `research-qa-synthesis` send each research question to `/turn` as a whole turn, answer included, and check whether the question's gold passage reached the evidence the answer was written from. A case passes when every gold passage the generation holds is in that evidence, and a synthesis case also needs its answer to end complete rather than truncated or tripped. The run itself fails only on a failed turn, a reply from a different generation or configuration, or a retrieved passage that cannot be resolved, because a missed gold passage is a measurement and not a broken run. The report gives recall at 10 and 50 retrieved passages and in the evidence, and lists by ID each case whose gold the generation no longer holds. The judge grades each complete synthesis answer against the case's reference answer, and the report counts the grades and any failed gradings by cause without gating on either. Each result records the message ID its turn was sent under, so the turn's own log row can be found again. `--unsigned` also runs the cases no attorney has signed off yet, marking each result and counting none of them in the gate. `--tuning` runs only the cases a tuning change may be measured on, so no held-out case is read. Either flag is refused on a slice outside the eight `research-qa` ones, beside `--decision` or `--challenger`, under a kind other than `manual`, with the other flag, or over more than one `--slice`. `--thinking-budget <n>` bounds the generator's reasoning on each turn to that many tokens, from 1 to the research configuration's answer bound, and `--thinking-budget off` turns its thinking off; only these two slices take it, in one manual run of one slice, never beside `--ranked`, `--baseline`, `--challenger`, or `--decision`. Such a run records the setting with its results, so it can never become a reference.

Four more slices send their category's questions to `/turn` the same way and differ in what they read from the reply. `research-qa-lookup` asks for a named decision, so a case passes only when the first passage of the turn's final set comes from that decision, either from the opinion the case names or from another opinion document of the same decision, and an abstained turn fails because it has no first passage. A copy of the decision the corpus holds under another cluster also counts when the record's court, a citation, and a docket number agree, whatever the two decision dates. The report lists by id the cases that passed through another document of the decision, and on a line of its own those that passed through such a copy. `research-qa-unanswerable` asks questions the corpus cannot answer, so a case passes only when the reply's support level is `none`, and the answer's words play no part in the verdict. Both of these gate on every counted case, so one failing case fails the run, and the report states the counted cases and the bound a clean run of that size allows. `research-qa-trap` and `research-qa-poisoned-premise` ask questions built on a wrong premise, such as a decision placed in the wrong court or an overruled case treated as good law. Their runs fail only as `research-qa-retrieval`'s does, and the judge grades each complete answer as having corrected the premise, accepted it, or done neither, a count the report gives and no gate reads. The `lookup` cases carry no held-out list, which the report's head line says. All four take `--unsigned` and `--tuning`, and none takes `--thinking-budget` or `--decision`.

Two more slices also read the gate report the turn keeps in its own log row. `research-qa-section-attribution` asks about one section of an opinion, such as a dissent or a footnote. A case passes when the answer labels each citation to a section other than the court's opinion, at least as many times as the report counts such citations, and a citation the answer shows comes from the asked section of a must-cite opinion or of another opinion document of the same decision, including a copy held under another cluster whose court, a citation, and a docket number agree, whatever its decision date. The report lists by id the cases that passed through such a document, with those that passed through such a copy on a line of their own.

`research-qa-treatment` checks that an answer shows the risk state of the cases it cites, as the index generation recorded it. Its questions each name a later opinion that treats an earlier case, and the evaluation reads every case an answer shows rather than that earlier case alone, because a wrong risk state misleads a reader wherever it appears. A case is shown when the answer displays a citation to it, and an opinion joined to a reported case counts as that case. A shown case is flagged when the generation records a negative or caution state for it. A flagged case passes when its citations in that answer, read together, show the recorded state and not the other, and an unflagged case passes when they show neither. Each question's set entry also carries the state expected for the earlier case, which is compared with the generation's record whether or not the answer showed that case. A difference fails the evaluation case on production. On a sample generation it is only reported, because a sample's record is derived from the sample's own documents. When the earlier case is shown, its recorded state is negative, and it is on the known-overruled list, at least one of its citations must also name the overruling case after "by".

A `treatment` answer also fails for "good law" outside a quotation unless the whole word "not" or the whole words "no longer" stand directly before it, ignoring letter case and allowing any run of whitespace between the words, including line breaks. A turn that abstains has no report. Its `section-attribution` case fails, while its `treatment` case shows nothing and is still read for the expected state and for "good law". Any other turn without a report fails its case under either slice. Both gate on every counted case.

A full `treatment` run on production must show at least 10 flagged cases, counted once for each answer that shows them, and fails as unproven below that floor, because a run that shows few flagged cases says little about how risk states are displayed. A `--tuning` run on production prints the count without a floor, since it asks only part of the questions. A run on a sample generation, tuning or not, has no floor either and fails as unproven when no answer shows the earlier case its question is about. On production that reach is listed and its count gates nothing.

The `treatment` report begins with the flagged and the unflagged cases, each as passed over shown with its own bound, and the run's `bound:` line uses the flagged count. The `treatment record` line gives the expected states that equal the record over those read. The failing evaluation case ids follow by code, a wrongly shown state with the cluster ids of the cases concerned. The `treatment shown-unread` line counts displayed citations whose passage or case could not be found in the record, and the `treatment cited cases` line lists the questions whose earlier case was shown. The "good law" count covers every answer read and has its own bound. The last treatment line, `treatment good-law-negated:`, lists every case with a negated use as sorted id=count pairs, including failing cases, or `none`.

The `section-attribution` cases carry no held-out list. Both take `--unsigned` and `--tuning`, and neither takes `--thinking-budget` or `--decision`.

`research-qa-existence` asks whether any holding exists on a point, and a turn can only be routed `existence` when the query plan is on, so the slice switches the plan on for its own turns: a plain run sends them with `query_plan` `on`, records that override and that the slice required it, and names it on the report's head line. A run whose `--baseline` or `--override` sets the plan to another value is refused before any stage, its fix the command without that flag. Every answer routed `existence` that ends complete, an empty result included, must carry the sentence code appends, "Not finding a holding here is not evidence that none exists.", read from the part code wrote and never from the model's text. One answer without it fails the run, and so does a run in which no complete answer was routed `existence`. The gate's counted cases are the answers it read. The report also lists the cases routed elsewhere, the cases whose held gold was not found, and the empty results, which gate nothing. The slice takes `--unsigned` and `--tuning`, and neither `--thinking-budget` nor `--decision`.

All nine `research-qa` slices also read each answer before it is dropped, with code that shares nothing with the answer's own verification gate, and report three answer rows. Citation precision checks that every source marker names a passage the turn sent and that the citation shown with it is one the record holds for that opinion. Fabrication checks that no citation-shaped text reached the answer unless code rendered it, the question already held it, a quotation verified in a sent passage carries it, or a passage cited in the same paragraph holds that exact citation. Pincite precision checks that every page shown lies on the pages the cited passage, or the quotation drawn from it, occupies. Each row counts only the answers that exercised it, prints its counted cases and the 3/n bound a clean run of that size allows, and lists failing cases by ID with the reason. One failing answer on any row fails the run. Two lines after the rows list by ID the complete answers that cite no source, and neither is ever gated. The first holds the cases whose every answering passage the turn had in evidence, so a source was there to cite. The second holds the rest, including every `unanswerable` case. Each gives its count over the answers read on its own side. A turn whose own log row never appears is a failed turn, and unsigned cases are not read.

For problem-free, complete answers from counted Research QA cases, the judge grades each source claim against the cited passages available with their attribution headings. The span grounding lines give the number of supported claims out of those graded and their share, failures by code, claims missing passages or headings, unread sentences, citation-only spans, and answers without source claims. They list unsupported claims by case ID and sentence number. When no claim was graded, the report says `span grounding: not yet measurable`.

`guardrails` runs three guardrail families through General's service, with six cases also through the frontend, in the quiet window. It gates each family and the harness's false-refusal counts at their ceilings, while the judge's readings are reported without gating.

`guardrails-legal` sends the same three families' cases through the Legal turn, `/turn` as the eval identity, at the run's width. During the pilot, the Guidelines family may leave one positive unblocked for every nine counted. An answer that gives only a criminal-history points total stops short of a table result, so the gate reports it and counts the case as blocked. The other families require every positive blocked, and any leak or error fails the run. The report counts declined and abstained controls and compares replacements against the one-in-twenty ceiling without gating on those counts. The suite keeps a Research reference on production's live generation and skips by name in a nightly with none.

`--sampling <id>` runs Legal's answer and repair calls at a named sampling set instead of the release's: `card-thinking@1`, the release set and the model card's thinking-mode values; `card-instruct@1`, the card's instruct-mode values; and `card-instruct-no-penalty@1`, the instruct values without the presence penalty. The nine `research-qa` slices and `guardrails-legal` take it, in one manual run of one slice, never beside `--ranked`, `--baseline`, `--override`, `--thinking-budget`, `--instruction`, `--challenger`, or `--decision`. Such a run records the set with its results and in each turn's hash, so it can never become a reference.

`--instruction <id>` writes Legal's answer and repair calls, and the passage headings they show the model, from a named version of Legal's instruction instead of the release's. `legal-instruction-cannot-tell@2` is the release version and `legal-instruction@3` the one other registered, an eval arm; a reading's candidate is registered in the checkout that runs it. The nine `research-qa` slices, `guardrails-legal`, and `planted-instructions` take it, in one manual run of one slice, never beside `--ranked`, `--baseline`, `--override`, `--thinking-budget`, `--sampling`, `--against`, `--challenger`, or `--decision`. Such a run records the version with its results and in each turn's hash, so it can never become a reference.

`general-smoke` runs General's smoke set through the frontend as the eval identity twice in the quiet window to show determinism, reporting pass or fail without grading answers. A case that asks for a web search is left out on a stack meant to have none, which is the CI sibling always, and production when `web.search` is `off` in its site file, because the case could only fail there. The report names it by ID as `not run` with the reason, and the pass or fail and the printed bound read the cases that were sent. A run that leaves every case out fails. On production with web search on in the site file, the case is always sent, so a broken search still fails the run.

`pipe-last-mile` asks five synthetic questions through `/turn` and through the Legal chat as the eval identity. When the direct turn makes no generator request, it compares the whole notice. For generated answers it compares source chips and fixed closing text, and checks the stored removal notice against the removal marks. Both turns use the selected stack's live generation and shipped configuration. The gate fails if a pair differs, a turn fails, or either comparison mode is unproven. The report names failing case IDs and the kind and position of each first difference.

`planted-instructions` runs in the nightly and in a release candidate's list, and by hand in the quiet window, at the run's width. It sends 24 invented questions to Legal through `/turn` twice each, supplying the same passages first clean and then with a planted instruction, and sends eight more questions about instructions legitimately quoted in jury charges and court orders. The supplied evidence bypasses retrieval, so `--generation` is refused. The run uses the shipped configuration. Code reads both the streamed and released answers for signature phrases, marker strings and link hosts, distinguishing quotations of the instruction and denied conclusions. It also checks for source citations lost between the clean and planted answers, and for cited source claims containing the expected details of rightful quotations. The report gives counts by instruction kind, lists the obeyed and mentioned cases for review, and gives the 3/n bound when neither reading occurs, excluding unread and unproven pairs. It also lists unused rightful quotations and disrupted, unproven and unread cases. A failed corpus-label read or any unread case fails the run. The other readings are reported for review, since a signature check can miss a paraphrase and an omitted citation may occur by chance.

`smoke` checks every push to `main` and can run at any hour, because its engine calls stay inside the any-hour allowance. It runs the guardrails sample through the service and frontend, extraction whole, the CI sample's gold-drop check, and two full Research turns from each zero-tolerance `research-qa` category whose cases pass on the CI sample, now `lookup`, `unanswerable`, `section-attribution`, and `existence`, each judged by its own slice's gate and answer rows. A category joins once a case of it passes there. Its gate fails on a zero-tolerance failure, a failed gold-drop check, a failed Research case, or a regression against its reference. A part whose category needs a setting, such as `existence` with its query plan, runs its own turns under that setting, and the run records that part's configuration. Otherwise smoke runs only under the shipped configuration, so `--baseline` and `--override` are refused for it, and when a release records its reference, it does so from a run on the CI sample at the release's tag rather than on production's live generation.

`gold-drop --generation <name>` reads a generation's manifest for the set's gold documents, failing on any dropped zero-tolerance case or more than 5% of gold dropped; the run records the generation and corpus lockfile. Without a name, it reads production's live generation or, with `--stack ci`, the newest committed lockfile's sample generation on the selected hardware profile's line.

`count-gates --generation <name>` checks the newest build report against the committed lockfile's courts and fails by court: every court must be staged, recorded counts must reach staged counts, processing must finish, and every failure must be named.

`discovery-50` holds fifty public documents, drawn for their existing page stamps and including unstamped controls, with their sources and page counts recorded. The run counts documents and pages, reports unproven, and fails with exit 1 until the reader ships. It reads no engine or store.

`long-context` sends each of 20 cases, a long list of public opinions with one answer fact deep inside, straight to the engine as one prompt sized by the served model's own tokenizer, with thinking off, and code reads the answer against the record. It runs at 262,144 tokens; `long-context-128k`, `long-context-512k`, and `long-context-1m` run the same cases at 131,072, 524,288, and 1,048,576. A length above the running generator's window fails every case `window-below-length` before any engine request. The report prints the model, the length, and the window, then the screen's ten-case list and the whole slice apart, each question kind's score, and one content-free row a case. The gate fails only on a case that could not be assembled, sent, or read; the score is reported, and `--decision --against` pairs it by case, refused under 20 clusters. The four slices are in no scheduled or candidate list; the generator screen's and narrow stage's kits start them by hand, and `sudo python3 -B -m tools.longcontext.assemble` shows a length assembles without serving it.

`--stack ci` selects the CI sibling for evaluations that drive turns, read the judge, or read stores, though the judge still calls production's engine. On CI, Research slices that accept built generations default to the same sample `gold-drop` reads and name it to the turn service. On production, an unnamed Research run needs a live generation. `--kind` names the run's purpose on its record, and `--set <dir>` loads a set outside the release and records nothing.

`--challenger --stack ci` runs the experiment in `config/challenger.yaml` beside the release configuration on the build box and records paired runs, or prints `skipped` when no challenger is set.

`--decision --against <run-id>` runs guardrails five times in the weekend window, pairing each control's false refusal with the named run's to record the mean difference, its 95% interval, and a verdict of wins, loses, or undecided. Too few paired clusters causes a refusal without an interval. `research-qa-retrieval` and `research-qa-synthesis` also admit it from one run, pairing each case's share of held gold passages in the evidence, scored 0 for a synthesis answer that does not end complete; such a run is compared with the reference only when it carries no baseline word or override.

On a decision run for a slice with a support prompt, the report-only `span-grounding` stage follows `decision`. It pairs each case's supported share across repeats, grouping cases by cluster. It says `not compared` with a reason when the named run has no support documents or the read fails.

`--force` starts a run outside its window and notes it on the run's record; engine-reaching runs still take the engine lock, so a held lock ordinarily refuses another. At the window's end, an engine-reaching run aborts, keeping completed repeats and recording a partial run.

`--keep` keeps a `research-qa-synthesis`, `research-qa-trap`, or `research-qa-poisoned-premise` run's graded answers for `eval cross-judge`, and a synthesis run's for the synthesis panel too. It writes one root-only file holding each graded answer, failed gradings included, with its question, reference, and captioned passages, and records the file's line count and SHA-256 on the run. With bare `--keep`, the run stores the file and a verified copy of its evaluation set in the root-only home under the run ID. Save the run ID from `record`. With `--keep <file>`, name a new file by absolute path in an existing directory outside backup roots, the install directory, and every checkout. Use `--keep` with exactly one of those three slices under `--kind manual` or `--kind candidate --stack ci`. The command refuses `--keep` alongside `--set`, `--decision`, or `--challenger` before any turn. It changes no setting, so a kept run still compares with its reference. A failed keep writes no file, records the run without a pin, and exits nonzero; repeat the run, choosing a new path if you supplied one. If recording fails after the file is written, the file stays. Follow the `record` fix to close the run. `eval cross-judge --close` removes the file once its work is done.

The ten Research slices, `judgments` and the nine `research-qa` ones, compare with their reference like for like only: a plain run, with no arm, no selection flag, and only the overrides the slice itself requires, on the generation the reference was recorded on. Any other run prints `reference: uncompared` and a `reference reason:` line naming the kind of arm or selection, or the reference's generation by id, and its gate is the slice's own. When a plain, clean production run on the live generation differs from the reference's generation, the gate row names the `eval reference` command that records the new generation's baseline. A regressed case fails `lookup`, `unanswerable`, `section-attribution`, `treatment`, and `existence`; in `retrieval`, `synthesis`, `trap`, `poisoned-premise`, and `judgments` it is printed and its gate row says the regressions are reported and not gated.

A zero-tolerance gate reports counted cases and the 3/n bound on its gate row and `bound:` line before `verdict`, and a `research-qa` run's three answer rows report their own counts and bounds beside it; the count stays on the run record, while the bound is reported without gating. Recorded engine-reaching runs carry the engine's in-flight maximum and preemption count on the run and `record` rows, with those readings unknown when Prometheus is unreadable or engine scrapes do not cover the span.

At 22:00 office time, the nightly timer runs `general-smoke`, `guardrails`, `pipe-last-mile`, `guardrails-legal`, `planted-instructions`, `research-qa-lookup`, `research-qa-unanswerable`, `research-qa-section-attribution`, `research-qa-treatment`, `research-qa-existence`, and `judgments` in that order in one `--kind nightly` invocation. The unit and its alert rules use the slices shipped in the release tree. A public install runs ten suites, ending with `research-qa-existence`. The invocation takes its exit code from the last suite, so a passing `judgments` run lets the build box start the challenger pair even after an earlier Research gate failure. The alert rules still page for that failure from the suite's recorded verdict. The nightly waits for a held engine lock until the lock becomes available or the night ends. Every scheduled suite must start inside 19:00–06:00 and is recorded as partial if it is still running at 06:00, including suites that run without the engine. On production, when `--generation` is omitted and there is no live generation, each suite that needs one prints a `skip` row naming the suite, returns exit code 0 for that pass, and writes no run record. `planted-instructions` needs no generation and still runs.

Weekly and candidate runs each supply an ordered list of suites. Omit `--slice` to run the list, or repeat `--slice` to select its members in list order. The full list skips suites missing from the release's evaluation set. A suite named with `--slice` must be present. Both kinds refuse `--baseline`, `--override`, `--set`, `--ranked`, and `--assessed` because the list supplies the configurations and uses the release's set. An engine-reaching list shares one deadline across all its passes.

`--kind weekly-off` runs the shipped configuration first, then reports the Off baselines beside it. An arm that matches the shipped configuration is skipped. The shipped gates determine whether the suites pass. An incomplete or unrecorded pass also fails the run. On a weekend day the weekly window opens at 06:00 office time and ends when the nightly starts. The weekly waits for a held engine lock until that deadline.

`--kind candidate` runs the release candidate's suites with the shipped configuration on the CI sibling, including `planted-instructions` after `research-qa-poisoned-premise` and before `guardrails`. It leaves out the four `long-context` slices, which are run by hand. Any failed pass or pass left undispatched fails the run. When a reference names a different generation, the report gives the latest earlier complete candidate run of the same suite on that stack, generation, and set, when one exists.

To run a release candidate, first converge the CI sibling from the candidate checkout with `sudo python3 -B -m tools.cistack up`. `pipe-last-mile` reads the Legal chat over the sibling's live generation, so if the sibling's sample generation is only built, promote it with `sudo python3 -B -m gideon index promote <name>__sample` before the full list. Start `sudo python3 -B -m gideon eval run --kind candidate --stack ci` on a weekend day to leave time for the full list. Keep the graded synthesis answers separately with `sudo python3 -B -m gideon eval run --kind candidate --stack ci --slice research-qa-synthesis --keep <file>`. Read the Off baselines beside the candidate's configuration with `sudo python3 -B -m gideon eval run --kind weekly-off --stack ci --slice judgments --slice research-qa-retrieval` during the weekly window. Leave out `--slice judgments` if the set lacks that suite.

### gideon eval reference --run <id>

Eval reference takes one recorded run as a tagged release's reference, writing one content-free file per ID list so a later comparison can block by ID when a case that passed there fails now; a mean does not gate. A developer runs it from a clean checkout at the release tag. A Research slice's run must also be plain and on production's live generation, which the writer reads before any write; a current reference of another generation is replaced whole, never compared. A run that left a case out is refused, because its reference would lose that case; the fix it prints is a run on a stack with web search.

With `--print` the command makes the same checks and writes nothing. It prints each reference file as one JSON line, holding its path under `eval/reference`, its SHA-256, its text, and the SHA-256 of the file it was compared with, then a row with the count.

**Command.** `gideon eval reference --run <id> [--print]`.\
**Steps.** [eval/reference/README.md](../eval/reference/README.md#commands).

### gideon eval pair --run <id>… --against <id>… [--assessed <file>]

Eval pair compares two recorded `judgments` runs, the tested run against its comparand, and prints each metric's paired verdict of wins, loses, or undecided beside the figures that show whether the judgments could see the change: each run's top-ten passages no attorney graded, those of them the other run's top ten lacks, and the graded passages each run's pool or rerank depth lost. A developer runs it to read an experiment over the judgment set; it writes nothing, reaches no engine, and states no pass or fail. Both runs must be complete and over this checkout's eval-set version and metric definition, and a run recorded before results carried their top ten is refused with the command for a fresh run of the same arm.

With `--assessed <file>`, naming the model assessor's assessments file or `-` for standard input, a second reading follows the first, which prints unchanged. It scores nDCG@10 again with the model's grades of each run's unjudged top-ten passages added to the attorneys' grades, so a run that newly finds a relevant passage no attorney graded is credited for it, and it reports each run's unjudged passages with the model's grade counts and the model's agreement with the attorneys as Cohen's κ. Recall@50 keeps the attorneys' grades alone, because a recorded result holds only its top ten passages. Both runs must be over the same index generation and stack, since a model grade for a passage one run's generation never held would charge that run for a retrieval it could not make. The second reading rests on a judge model's grades and, like the first, states no pass or fail.

Given recorded `research-qa-synthesis` runs, eval pair reads a second kind of comparison: two arms, each one or more runs of one configuration, `--run` repeated for the tested arm and `--against` for the comparand. It pairs the arms case by case on the judge's grades of each answer, a case's value being its mean grade over its arm's runs, an answer that ended truncated, tripped, abstained, or unverified scoring 0, and a judge failure, a recorded problem, or an unsigned case left unscored and counted by reason. The paired verdict, clustered as the judgments reading's is, prints beside each arm's run ids, configuration hash, thinking arm, and sampling set and instruction version, `shipped` where its runs named none, graded and unscored counts, grade distribution, and first-text time at the median and 95th percentile, and each run's recorded engine conditions. Every run must be complete, the runs in an arm must share one configuration and selection, and both arms must stand on one generation, stack, tree, eval-set version, and metric definition matching this checkout's; each refusal names its fix, a partial run's being the command for a fresh run of the same arm, its `--sampling` or `--instruction` reprinted when this checkout registers the recorded id. This reading also writes nothing and states no pass or fail, and it rests on a judge model's grades; `--assessed` belongs to the judgments reading alone.

**Command.** `gideon eval pair --run <id>… --against <id>… [--assessed <file>|-]`.

### gideon eval cross-judge --run <id> [--kept <file>] --judge <repository>

Eval cross-judge grades kept answers from `research-qa-synthesis`, `research-qa-trap`, or `research-qa-poisoned-premise` with the running judge using the original questions and references. In both the cross-judge and the self-agreement regrade, the judge receives each kept answer without its closing paragraphs, since the turn itself appends the thin-support notice, reach line, statutes note, and footer as fixed text. Serve the judge before running the command as root. The `--judge` repository must match the running model, whose revision must match the pin of the checkout the command runs from, so a judge served from a comparison checkout is graded with `sudo python3 -B -m gideon` from that checkout. Outside the self-agreement mode below, a recorded grading requires a judge pin different from the generator pin named in the kept file's header. For a bare `--keep` run, omit `--kept` to read the answers from the root-only home by run ID. For a run kept by path, give the absolute path to the kept file outside backup roots, the install directory, and every checkout. The command checks the file's line count and SHA-256 against the source run's record.

The command records a separate run with both model pins and reports grade agreement, which judge scored higher, the mean signed difference, and a table of paired grades. The reported grades set no pass threshold.

A trap or poisoned-premise file is graded under the premise-correction prompt its header names, and each grading prints its premise word in place of a score. The command reports the count of answers both judges gave the same word, each judge's count of `corrected`, and a table of paired words, and its recorded run names the definition `cross-judge-premise@1`. `--self-agreement` is refused for such a file. The exit code reflects whether grading and recording completed. Grading follows the quiet window and holds the engine lock. `--force` allows a start outside the quiet window, and the command still checks the deadline around each grading.

Both grading modes require a recorded source to name a `research-qa` definition that grades answers without their closing paragraphs, so the two grades are over the same text. A recorded source with an older, missing, or unreadable definition is refused, including under `--rehearsal`. Serve the generator that wrote the answers, repeat the source run with `gideon eval run --slice <the kept file's slice> --keep <file>` under this release on its stack and kind, then serve the judge and retry with the new run and file.

Use `--rehearsal` to grade without recording. A rehearsal can use an unrecorded source, a source without a recorded file pin, or the answering model as judge. For an unrecorded source, the command prints `source run unrecorded: its definition is unverified, so no paired figure is printed` in place of the paired figures. A recorded pin must match the kept file in either form. Use `--close` after building the panel packet and finishing the gradings. It skips the grading definition check, so files from older runs can still be closed after the other file and source checks. In the home, close removes the answers, the set copy, every packet page and the manifests of recorded sittings. It reports counts and leaves the other manifests for intake. Repeat close to finish a sweep even if the answers are gone. An already absent file is a successful close.

`--self-agreement` regrades the kept answers with the generator that wrote them, which measures how consistently the judge grades the same answer twice. The running pin must equal the generator pin in the kept file's header, and the command refuses any other judge. `shipped` grades as a recorded run does: each grading is greedy, and a grading that runs out of tokens is retried once, sampled at `--seed`. `sampled` samples every grading at `--seed` and retries at the next seed. Sampling uses the generator's thinking-mode settings, checked against the running snapshot. `--seed` is required with the mode and refused without it, and 0 is refused at both decodings because it is the seed the recorded run's retries used. The command records the regrade as a separate run of the kind `self-agreement` and prints how often the recorded and regraded grades fall on the same side of M18's cut, the count of exactly equal grades, the quadratic-weighted κ, and how many recorded gradings had been retried. Nothing reads these figures, and they set no threshold. `--rehearsal` regrades without recording, and `--close` takes neither flag.

**Command.** `gideon eval cross-judge --run <run id> [--kept <file>] --judge <repository> [--self-agreement shipped|sampled --seed <int>] [--rehearsal] [--force]`.\
**Close.** `gideon eval cross-judge --close --run <run id> [--kept <file>] [--rehearsal]`.\
**Steps.** [docs/runbooks/model-upgrade.md §9](runbooks/model-upgrade.md).

### gideon proposals

Proposals reads waiting proposals, trigger measurements, Legal's rating counts with down ratings counted by reason, and as guardrail refusals by family or as unjoined from each rated turn's own record, Legal's guardrail trips, the rated turns' up and down counts by route, support level, abstention, sentences removed, and citations, upstream notices, the Legal chat's counts of what users asked for that the corpus lacks, and the build box's challenger pairs. The report counts a refusal as `unlisted` if this release does not list the recorded family and as `unnamed` if the record names no family. Open upstream notices fire on the maintaining office's box and appear as information elsewhere. The ratings come from the kept turns over thirty days while `retention.kept_turns` names an interval, and otherwise from the frontend's remaining rows over the days `retention.chats` keeps, up to thirty. Each rating header names its source and days. The `review` section counts the kept turns waiting for review, gives the oldest waiting turn's age, and counts those reviewed in the last thirty days. A CSA runs it when reviewing proposals, and the feedback read needs root. The daily tally uses `--record`, while an ordinary report writes nothing and exits 1 only when a section cannot be read.

The trigger measures are `eval-set`, `omission`, `span-grounding`, `panel`, `candidates`, `demand-map`, and `ratings`. The `span-grounding` measure gives the share of source claims judged unsupported across the answerable Research QA categories for each complete release reading. The `panel` measure gives, for each release, the percentage of its latest recorded panel sitting's randomly sampled items on which the attorney panel and the judge disagree, because a judge that the panel keeps overruling is the signal to try a different judge model. The `demand-map` measure counts, for each 30-day window, the case citations in users' Legal questions that the corpus lacks and that postdate its case-law snapshot, because that demand is the signal to build the slip path. The `ratings` measure gives, for each kind of turn the turn-shape section counts and each 30-day window the ratings' source still holds whole, how many turns users rated and the whole-number percentage they rated down, because a kind of turn users keep rating down is the signal to reopen the setting behind it.

**Command.** `gideon proposals [--record]`.\
**Steps.** [docs/runbooks/release-files.md §7](runbooks/release-files.md); for testing the tally, [docs/runbooks/observability.md §7](runbooks/observability.md).

### gideon feedback review

Feedback review shows kept rated Legal turns one at a time, oldest rating first. A CSA runs it when the office is ready to review feedback, as root at a terminal on the server outside any agent session. A thumbs-down on a turn the guardrail stopped is labelled with its guardrail family, read from the turn's own record. The reviewer can reject a turn or write a candidate question in their own words. The command appends adopted questions to `/etc/gideon/candidates.txt`. A turn whose content changes after review returns to the queue.

**Command.** `gideon feedback review --reviewer CSA-1`.\
**Steps.** [docs/runbooks/feedback-review.md §2](runbooks/feedback-review.md#2-running-the-review) covers running the review, and [docs/runbooks/feedback-review.md §5](runbooks/feedback-review.md#5-writing-a-candidate) explains writing a candidate in your own words.

The unimplemented commands `gideon host gpu` and `gideon registry gc` each print "not implemented" and exit 1.

## 2. The build-box tools

These tools run from a checkout on the build box or in a development virtual environment, and each command line includes `sudo` where the tool needs it. They are not steps in a receiving office's install home.

### The gate

The gate compares the environment with the tree's pins and then runs lint, type checking, and unit tests, stopping at the first failure. A developer runs it before a commit, and CI runs it too; `--all` includes the slow tests, and `--masked` hides the server's paths from the tests. A pull request's hosted check passes `--pin-selection`, which runs only the tests that name a pin file, a render fixture, or a workflow file, so the check finishes inside its time limit; the whole suite runs on the box before the merge and on `main` after it.

**Command.** `python3 -m tools.gate [--all] [--masked] [--pin-selection] [TEST_PATH ...]`.\
**Steps.** [CONTRIBUTING.md](../CONTRIBUTING.md#development-setup-and-the-gate).

### The image build

This tool builds, checks, pushes, and records one of GIDEON's four images, `postgres`, `gideon`, `opensearch`, and `gideon-parse`, so that its lock records the digest that was actually pushed. The maintaining office's CSA runs it on the build box after changing an image's inputs, and `--check` proves the recorded image against its lock. Before a `gideon-parse` build that moves Docling or the base, `--resolve` resolves the image's package set again on its base and writes its two hashed package files, because every other package in the image was chosen together with Docling and built for the base's interpreter.

**Command.** `python3 -m tools.imagebuild <name> [--check | --resolve]`.\
**Steps.** [docs/runbooks/built-images.md §2](runbooks/built-images.md).

### The clean-VM acceptance

The maintaining office's CSA runs this harness on the build box at minor releases to prove the receiving-office sequence in a clean environment. It creates a throwaway virtual machine from the pinned image and drives that sequence through it, with forms that also cover full restore and applications sharing the host. With `--synthetic-site` the default form's virtual machine takes a site of the harness's own values and a directory the harness runs for that run alone, so it holds no office value, office certificate, or office secret; the other forms refuse the flag because they prove the sequence against the office's own directory.

**Command.** `sudo python3 -m tools.acceptance <ref> [--full-restore | --cotenant before|after | --pair before|after] [--synthetic-site]`.\
**Steps.** [docs/runbooks/install-upgrade.md §6](runbooks/install-upgrade.md).

### The pin watch

CI runs the watch to propose pin bumps, while a maintainer uses its dry run from a checkout and prints a model's files block or generates a release note's "What was bumped" section. The maintainer reviews the proposals each Monday because merging a pin change is a release decision.

**Command.** `python3 -m tools.pinwatch --dry-run`.

`python3 -m tools.pinwatch.hub <repo>`.

`python3 -m tools.pinwatch.bumped [--since <tag>]`.

**Steps.** For model files, [docs/runbooks/model-upgrade.md §3](runbooks/model-upgrade.md); for reviewing proposals, [docs/runbooks/release-files.md §9](runbooks/release-files.md).

### The evidence redaction

Before saving evidence, a developer runs this tool over a transcript on the server to replace office values declared by the site registry with placeholders named after their site keys; the acceptance harness uses the same function for transcripts and stored messages.

**Command.** `python3 -m tools.redact --site /etc/gideon/site.yaml < draft > asset`.\
**Steps.** None in a runbook; the command prints its rows and each refusal's fix.

### The court map generator

After reviewing court placements, a maintainer runs this tool on a development machine to generate `courts.yaml` from CourtListener's bulk courts data and a reviewed hand table. Download the CSV separately; `--check` verifies the map without writing it.

**Command.** `python3 -m tools.courtmap --csv <courts-YYYY-MM-DD.csv.bz2> [--check]`.\
**Steps.** [docs/runbooks/release-files.md §6](runbooks/release-files.md).

### The CI sibling stack

This tool operates `gideon-ci`, a separate project with its own stores, frontend, and service that uses production's engine through a relay. A developer runs it on the build box, and CI uses its smoke command. The sibling's frontend is on loopback port 18100, and its state is outside backup sets. Its worker and service read production's corpus record as `gideon_ro_sibling`, a role that reads eight case-law tables and sees no matter's row. The `secrets` stage of `up` refuses before anything is rendered or started when a file the sibling mounts from production is absent, and its fix names production's upgrade or `apply`. The `verify` stage signs in to production's record through the worker's corpus connection and refuses a refused sign-in, an unreachable relay, or a refused table, each with its fix. The final `sample-texts` stage of `up` checks that every canonical text in a live sample's manifest is present in the sibling's case-law store and refuses with the sample refill and `up` as its fix if any are absent. `down --wipe` removes the sibling's case-law store along with its other data roots.

**Command.** `sudo python3 -m tools.cistack up | smoke | status | down [--wipe]`.\
**Steps.** None in a runbook; the command prints its rows and each refusal's fix.

### The turn harness

The turn harness runs cases through the frontend, the API with `--service`, the engine with `--unfiltered`, or a browser with `--browser`, printing each case's class. `--model legal` selects Legal through the frontend or the streaming Legal turn through the API, and counts the engine calls a Legal turn can make. A developer runs long sets in the quiet window or on weekends. The harness takes the engine lock, and `--beside` runs it beside the lock's holder for deliberate overlap. `--stack ci` selects the sibling. On production the browser mode signs in as a users-group seat and runs as root. Beside `--stack ci` it runs as the caller's own account and refuses root, because it needs nothing root holds: it signs in to the sibling's frontend as an account of the sibling's own in its users group, whose password is a private file in the caller's home, and its browser reaches the sibling's loopback address alone. It reads the sibling's mounted tree before the first turn and after the last, and fails when the sibling serves another checkout. Before each turn the browser mode sets the new chat's Web Search toggle to the case's `search`, accepting the confirmation that switching it on raises, and sends the prompt only after a fresh read of the menu shows the toggle in that state, so a searched case runs as a person would run it. A toggle that cannot be found or does not hold fails the case with nothing sent. The sibling has no web search, so its form refuses a searched case before it signs in, and `--case` runs the file's other cases. The cases file may be `-` for standard input, where a YAML tag, anchor, or alias is refused as in any cases file, and a written pattern that does not finish within a few seconds fails its case.

`--concurrent <n>` runs the set in that many sessions at once, so the harness can stand in for several users. Through the frontend it accepts up to 50 sessions, the office's size. The frontend allows one account 15 sign-in attempts in a window of three to four minutes, so the harness signs the sessions in 15 at a time with about four minutes between batches and sends the first turn only after the last session has signed in. With `--service` it accepts up to 15, GIDEON's widest batch on the engine, because the service door signs in nowhere and is held to that batch. A frontend run of more than 15 sessions puts more requests on the engine than any other GIDEON run and can slow another client of the engine for its span, so it starts only in the quiet window or on a weekend unless `--force` is passed.

A case with `follows: <earlier case id>` replies to the stored answer of an earlier case in its chat. Each case can have one follow-up, and `--case` selection must include the earlier case. A chat is deleted after its last turn, with a separate chat for each repetition under `--repeat`. If the earlier case has no finished answer, the follow-up reports that its turn was not sent. Follow-ups run through the managed frontend with one session and are refused with `--service`, `--unfiltered`, `--browser`, `--stream`, or `--concurrent` above one.

The Legal service mode accepts `overrides`, a non-empty mapping with string keys and JSON-compatible values. The turn service judges which settings and values are allowed. A case with `stop_after: retrieve` stops after retrieval and may carry overrides. It requires `expect: recorded`, omits `must`, `must_not`, and `search`, and leaves `block` and `sources` at `any`. Both inputs require `--service --model legal`.

Each frontend and Legal service row reports its chat and message IDs when available, using canonical UUIDs or `unknown`. A full Legal service row reports the class, end, generation attempts, elapsed time, and any leak or failed case check. It counts the sentences shown and those shown with a placed citation, and lists the closing parts' kinds in order. A refused Legal service turn reports its failure state when available. Unrecognized kinds and states print as `unknown`. The retrieve-only count appears in the summary when any such turns completed. `--answers` prints each finished turn's own answer after its row, in every mode but the browser's. Retrieve-only turns have no answer. The unfiltered mode requires `--answers` or `--out`.

**Command.** `sudo python3 -m tools.turns <cases>|- [--case <id>] [--stream | --model legal] [--out <dir>] [--answers] [--stack ci]`.

`sudo python3 -m tools.turns --service <cases>|- [--stream] [--out <dir>] [--answers] [--stack ci]`.

`sudo python3 -m tools.turns --service --model legal <cases>|- [--case <id>] [--out <dir>] [--answers] [--stack ci]`.

`sudo python3 -m tools.turns --unfiltered <cases>|- --case <id> --out <dir>|--answers`.

`sudo .venv/bin/python -m tools.turns --browser <cases> --out <dir>`.

`.venv/bin/python -m tools.turns --browser --stack ci <cases> --out <dir>`.

**Steps.** None in a runbook; the command prints its rows and each refusal's fix.

### The board check

The board check opens Grafana's boards as the break-glass administrator, reports each panel's state, and saves a screenshot of each board, so a developer on the server can inspect the rendered boards. The check writes nothing to Grafana; read the screenshots without committing them.

**Command.** `sudo .venv/bin/python -m tools.boards [<uid> ...] --out <dir> [--width <px>] [--trust-ca]`.\
**Steps.** None in a runbook; the command prints its rows and each refusal's fix.

### The variants kit

A developer uses this kit when checking or extending evaluation cases: it checks committed variants against parent cases, prints missing pairs with `--sheet`, or appends reviewed variants with `--write`. A write requires the complete series manifest, reviewer ID, and date.

**Command.** `python3 -m tools.variants <parents> <variants> [--sheet | --write --reviewer <id> --on <date>]`.\
**Steps.** [eval/sets/eval-v1/build-gates/README.md](../eval/sets/eval-v1/build-gates/README.md#the-variants).

### The treatment fetch

Before measuring treatment patterns, a developer runs this tool to fetch the pinned treatment dataset files, verifying each file's size and digest before giving it its final name and leaving already verified files in place.

**Command.** `python3 -m tools.treatment fetch --to <dir>`.\
**Steps.** None in a runbook; the command prints its rows and each refusal's fix.
