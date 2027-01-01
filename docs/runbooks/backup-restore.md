# Backup, restore, and the drill

This runbook arrived with `v0.0.18`. GIDEON makes its own backup set: everything needed to bring it back on a bare machine, taken as one unit with a manifest that inventories every file. One push copies the set off the box, and an upgrade's rollback restores the pre-upgrade set.

Each run is kept as an `audit_log` row of kind `backup_run`, `backup_push`, `backup_drill`, or `restore`, which can be queried, and not as a log line. The backup target's side is described in §3 of [`office-services-setup.md`](office-services-setup.md).

## 1. What runs, and where it lives

| What | Where | When |
|---|---|---|
| The pgBackRest repository holds periodic full and nightly incremental backups and the retained archived WAL segments, encrypted with `aes-256-cbc`. | `/data/backup-staging/pgbackrest-cipher/` | The `postgres` service archives WAL continuously, sending each segment as it closes, at most every 5 minutes. |
| Each run makes one backup set with `manifest.json`, `secrets.tar.age`, `files/<root>/` for every snapshotted root, and `data-bulk-cas.listing`, the names and sizes of the store objects the set pins. | `/data/backup-staging/sets/<label>/` | `backup run` runs nightly at 01:00 office time by `gideon-backup.timer`, or by hand. |
| Every set whose `manifest.json` reads `version` 2 pins its objects in this one copy of the content-addressed store, which each run adds to and never rewrites. | `/data/backup-staging/data-bulk-cas/` | `backup run` adds objects in two passes, and its `prune` removes those no remaining set's listing names. |
| The off-box copy consists of dated hard-linked snapshots of the whole staging directory. | `<backup.target.path>/<label>/` on the target | `backup push` runs right after the nightly run in the same unit. |
| A protected copy is the target's own read-only point-in-time copy of the backup directory. It keeps snapshots beyond the backup login's power to delete. | One directory per copy under `backup.target.protected_path` on the target | The target takes its own daily copy, at 12:00 office time in the example in docs/runbooks/office-services-setup.md §3. The nightly push checks the login's permissions. With the path set, the drill reads the newest complete snapshot through it to prove the protected data can be restored. |
| The drill uses the throwaway project `gideon-drill`, on loopback port 18090 with no Caddy. For the local set on a GPU host it also runs its own Qdrant, OpenSearch, and `gideon-api`, which reaches production's model servers through the drill's own relays under the engine lock. With the protected path set, the drill then restores Postgres from the protected copy to check recovery without the live directory. | `/data/drill/`, including `protected/` during the fetch and checks | `backup drill` runs on `backup.drill_interval`, a Saturday at 04:00 office time by `gideon-backup-drill.timer`, or by hand. |
| The drill retry checks whether the last drill was refused on the engine lock and queues the drill when neither the nightly evaluation nor a drill is running. | `gideon-backup-drill-retry.timer` | `backup drill --retry` checks every day at 04:00 office time on GPU hosts. It skips missed firings. |
| The standing developer sibling `gideon-ci` uses loopback port 18100 and production's engine through its relay, with no Caddy. It is outside the backup set and is rebuilt from scratch by `down --wipe` then `up`. | `/data/ci/` | A developer or the runner's jobs start it with `sudo python3 -m tools.cistack up`, and `down` stops it. |

A fifth line, the **quarterly full off-box re-hash**, arrived with `v0.0.22`: `gideon-backup-verify.timer` runs `backup push --verify-all` on the second Saturday of January, April, July, and October at 04:00 office time. Like the drill, it is ordered after the backup unit.

Since the same release, a night without an applied `backup_run` row or a `backup_push` row (26 h), a drill overdue by three days past its interval, or any of the four units in systemd's `failed` state sends a page-class email to `alerts.recipients[]` (`observability.md` §4). The Backup board shows the recorded runs.

Times are office time, held on two carriers since `v0.0.19`. Provision, the command that brings the box's host layer to its target state, sets the host clock to `office.timezone` in its `timezone` step, and every rendered timer's `OnCalendar` carries that zone as a suffix. The units therefore fire at the office hour whatever the host clock says, and `systemctl list-timers 'gideon-*'` shows the office-local instants. Set and snapshot labels stay UTC timestamps.

Apply brings the running stack in line with the site file and verifies it. **The first `host provision` and `apply` after `v0.0.19` switch the clock**, and a persistent timer whose office-time hour has already passed since its last run then fires at once, one time. Made during the office day, the switch runs today's backup-and-push and the reconcile immediately, about a minute each; made between 03:00 UTC and 01:00 office time (for TNMD, 10 PM to 1 AM Central in daylight time, 9 PM to 1 AM in standard time), it runs neither.

A drill runs at once whenever the server has drilled before and waits for a running backup, because `gideon-backup-drill.service` is ordered after `gideon-backup.service`. Run `gideon logs backup users-reconcile backup-drill` afterwards to see which jobs ran.

`backup run`, `backup push`, and `restore` share one lock, `/run/gideon/backup.lock`, so a second started while one runs refuses before any stage. The refusal names the running command, when it started, and its pid, and a refused nightly fails its unit like any other failure.

The six file roots in a set are `/etc/gideon`, the checkout the command ran from, `/data/registry`, `/data/bulk/openwebui`, and the two derived stores' own snapshot directories, `/data/fast/qdrant-snapshots` and `/data/fast/opensearch-snapshots`. The copy of `/etc/gideon` excludes `secrets/` and the rendered env files carrying secrets, including `/etc/gideon/rendered/postgres/env`.

A run that takes a full Postgres backup, whether the scheduled full, `--full`, or a labelled set, first asks each store through its own API for a snapshot of everything it holds into its directory, except OpenSearch's own dot-named indices. It keeps the newest snapshot per Qdrant collection and one OpenSearch repository snapshot, while the other nights carry the unchanged files by hard link. The stores' live data directories, `/data/fast/qdrant` and `/data/fast/opensearch`, are in no set, because a restore puts the indexes back from the snapshots. Losing one therefore costs hours rather than the days a re-embed takes.

The content-addressed store at `/data/bulk/cas` is another root: the run lists the live objects and copies what it listed into staging's one copy before the Postgres backup and again after its archive boundary, adding and never removing. It pins the two listings' sorted names and sizes in `data-bulk-cas.listing` beside `manifest.json`, whose `version` reads 2. A set whose manifest reads 1 holds its own copy under `files/data-bulk-cas/` and is read that way until it ages out.

The secrets ride only as `secrets.tar.age`, sealed to two age recipients named in the set's `manifest.json`, so the office can open a set anywhere and the box can open its own sets. The office recipient, `/etc/gideon/backup_age_recipient`, has an identity kept in one place, the office password manager. The box's recipient uses an identity readable only by root at `/etc/gideon/backup_age_identity`, which is never in a set and opens the box's own sets on the box.

Apply generates `/etc/gideon/secrets/pgbackrest_repository_passphrase` when absent, as `root:gideon` with mode 0440. It renders `PGBACKREST_REPO1_CIPHER_PASS` into the root-only Postgres env file, mode 0600, so archiving, backup, restore, and the drill all open the same ciphered repository. The passphrase rides off-box only in the age-sealed tarball. The file roots and the content-addressed store rely on the target's own protection because GIDEON encrypts the database backups, archived WAL, and secrets alone. Section 9 describes the older plaintext repository and its retention.

The server retains the local file sets for `backup.local_days` (default 7 days), and the target retains the dated pushes in its live directory for `backup.remote_days` (default 30 days). GIDEON has no monthly tier.

The Postgres repository reaches back further than the local file sets. Each push includes that whole repository, which keeps the newest full backup at least `backup.local_days` old, with every newer backup and the archived WAL needed to replay them. A nightly run takes a new full when more than seven days have passed since the last full finished, so fulls with the nightly runs on schedule fall about eight days apart. With the default local keep of seven days, a push can therefore reach back up to about 15 days.

A deleted chat can remain recoverable from the target for the repository history a push carries (up to about 15 days at the defaults), plus the time that push lives in the target's live directory (about 30 days), plus the time the target's protected copies can retain it after pruning (about 7 days with the example keep, equal to the protection period). Together they give about 52 days after deletion. This assumes repository expiry runs nightly, the push's prune finishes, and the target removes its protected copies on schedule. Delayed runs, a changed full-backup schedule, or deferred pruning can lengthen that period.

The nightly `backup_push` audit row records the oldest recoverable protected push, when one is found, in `protected.oldest_label` and `protected.oldest_age_days`. Read these fields for the age of the oldest push still present, and account for the repository history that push carries to determine how far back recovery can reach.

## 2. First-time setup on a box

1. `sudo python3 -m gideon host provision` installs `age` and `rsync` through its `host-tools` step. The `age-recipient` step generates the backup identity and prints it **once**, on the run that created it: `age identity (store it in the office password manager now): AGE-SECRET-KEY-1…`. Store it before doing anything else, because it is never written to the box. The recipient, the public half, is kept at `/etc/gideon/backup_age_recipient`, and a later provision run never regenerates the identity while the recipient exists.

   The `age-identity` step then mints the box's own identity at `/etc/gideon/backup_age_identity` (mode 0400, root) and prints nothing. That identity stays on the box, and a later run never regenerates it while it exists.
2. Configure the backup target per `office-services-setup.md` §3 with a plain SSH account, one path on one filesystem, and `rsync` and `sha256sum` on the target. The `preflight` command's `backup-ssh` check proves all three by writing a probe file and verifying it with `sha256sum -c`.
3. Configure the target's scheduled immutable copies of the backup directory and their retention, following the same section. Leave `backup.target.protected_path` unset until a copy includes the marker written by the first push. The preflight command's `backup-protected` row warns while that key is unset.
4. `gideon apply` recreates the `postgres` service with WAL archiving on, which takes about a minute. The stores row reports `pgBackRest stanza gideon current; archiving verified; repository cipher aes-256-cbc`, and the two timers are enabled. Since `apply` owns the stanza, `backup run` refuses until the stanza exists and the repository reports the required cipher.
5. On an empty repository, the stores row also says `repository holds no backup; a full backup is due`. Follow the successful apply's `Next: gideon backup run --full`, then run `gideon backup push`, followed by `gideon backup drill`. Each prints one row per stage and exits 0 only when every stage passed.
6. After the target takes its next copy, confirm that the copy holds the marker and add `backup.target.protected_path` as described in docs/runbooks/office-services-setup.md §3. Follow that section to check the protection using the backup login and the target's console.

## 3. Reading the rows

Each of the three commands prints one row per stage and exits 0 only when every stage passed. The lists below give each command's stages in the order they run.

- **`backup run`.** Before any row, it checks that pgBackRest reports the required cipher. A different reading refuses with `pgBackRest repository cipher is <cipher>. The release requires aes-256-cbc.` and the fix to run `gideon apply`. Its stages make one backup set in staging:

  - `intent` writes a `backup_run` row in the audit log before any work starts.
  - `indexes` reports each store's count and seconds on a full run: `qdrant: N collection(s) in S s; opensearch: N index(es) in S s`. On an incremental night it reads `skipped (incremental run; …)`, and in a restore's own safety set it reads `skipped (pre-restore run; …)`. In those cases the live snapshot directories ride as they stand. A store that cannot be reached or refuses fails the run with its logs command. A repository directory the store cannot write fails it with `host provision --only disk-layout`.
  - `files` reports `linked n of m sampled`, the hard-link verdict for the snapshotted roots against the previous set. Zero links with a previous set is a failure, because a full copy would hide a retention overrun. The store's copy in staging has no verdict.
  - `secrets` first proves that the passphrase file it will archive opens the ciphered repository, because the running container can still hold a value that was removed or replaced on disk. It then reports `secrets encrypted into the backup set for 2 recipients`. If the proof fails, no set is completed. Follow the passphrase recovery in section 4.
  - `postgres` takes the Postgres backup, its row reading `full` or `incr`, then sets the archive boundary and commits once past it before the WAL segment is archived.
  - `complete` takes a second copy of the content-addressed store and of the frontend's uploads root, reporting what arrived in each since the first pass.
  - `counts` records each table's row count in both databases, the figures the drill later compares with what it restores.
  - `manifest` writes the manifest and renames the set from its partial name.
  - `prune` reports `pruned N old set(s); data-bulk-cas: removed M object(s) from the store copy`. The removed objects are those no remaining set's listing names. When the last plaintext set ages out, the row also names `pgbackrest: removed the plaintext repository` (section 9).
  - `applied` writes the run's closing `backup_run` row, the applied row whose absence for 26 hours pages.

  A set is complete only once `manifest.json` exists. An interrupted run leaves a `.partial` directory that the next run prunes after a day.

- **`backup push`.** Its stages copy staging to the backup target as one dated snapshot:

  - `record` writes `push.json`, the snapshot's coverage record. It refuses when the newest set predates the repository cipher, naming `gideon backup run --full` as the fix.
  - `list` reports the complete remote snapshots.
  - `push` reports `transferred x of y bytes`. With a previous snapshot, a transfer above 90 % of the total fails the push, because snapshots must share one path on one filesystem so they can use hard links.
  - `check` re-hashes the newest set's manifest, `push.json`, the tarball, pgBackRest's info files and the set's backup manifest under `pgbackrest-cipher/`, plus 1 % of every root, on the target in `<label>.partial`. For the store, the sample is every hundredth object the set's listing names, in the snapshot's `data-bulk-cas/`. With `--verify-all`, it re-hashes every file. A failed check leaves the `.partial`, never a final name.
  - `finalize` renames the snapshot.
  - `protected` ensures an empty marker file stands in the target's live backup directory, then reads the protected copies when the site key is set. It calculates the newest complete snapshot's age from the UTC instant in its label to the push's start. The login attempts to create a probe and remove the marker from a copy holding that newest snapshot, preferring a copy that holds the marker. It confirms the copy and its marker, when present, are still readable after a failed attempt before counting it as a refusal. A successful create is followed by an attempt to remove the probe. A successful removal leaves the marker absent. Neither attempt modifies a snapshot's files.
  - `audit` writes the `backup_push` row with the protected reading under `protected`.
  - `prune` removes due remote snapshots.

  The protected reading passes in two states. With `unset`, the stage names the missing site key and says if the live marker could not be written. With `ok`, both attempts were confirmed refused and the newest protected snapshot is at most 36 hours old. Where available, the row gives the count of copies, the newest protected label and its age in hours, the oldest recoverable protected push and its age in days, and the result of each attempt.

  The other states make the stage refuse. Use the target setup in [docs/runbooks/office-services-setup.md §3](office-services-setup.md) to correct the cause, then run the push again.

  - `stale` means the newest protected snapshot is older than 36 hours even though both attempts were refused. The noon copy should normally contain the preceding night's push, about 24 hours old at the next push. A missed daily copy leaves it about 48 hours old, and a long first push past noon can give that reading once too. Check that the schedule runs and that the next copy contains a finished push.
  - `no-copy` means no protected copy holds a complete dated snapshot yet. Check that the snapshot schedule is enabled and points at the live backup directory, then allow the target to take its first copy after a finished push.
  - `unverified` means creation was refused but no copy holding the newest snapshot contains the marker for the removal attempt. Check that the push can write the marker in the live directory and that the target's next copy captures it.
  - `unreadable` means the copies could not be listed or a failure could not be confirmed as a refusal, as when a selected copy disappears before the attempts. Check the SSH account's read access, the configured directory, and that the target exposes its copies.
  - `writable` means the login succeeded at creating a probe or removing a copy's marker. Correct the target's protection and confirm its active immutable protection period in the target's console before relying on the copies.

  A protection failure occurs after the push's snapshot is final. The audit and prune stages still run so the completed push is recorded and its retention can finish. The command exits 1, causing the scheduled unit to fail and page. The same reading runs with `--verify-all`. The audit row holds `protected.state`, `protected.marker_written`, `protected.copies`, `protected.newest_label`, `protected.newest_age_hours`, `protected.oldest_label`, `protected.oldest_age_days`, `protected.create`, and `protected.remove`. Fields without a reading are null. The attempt words are `refused`, `succeeded`, `not-attempted`, or `unknown`.

  The prune renames each due snapshot to `<name>.removing` before removing it, so a removal cut short is never read as a snapshot and is the first one the next night's prune finishes. Each removal prints `removed remote snapshot <name> in <s> s`. It starts no removal past a deadline inside the unit's six hours: the unit's start plus its `TimeoutStartSec`, less ten minutes. A hand run counts from its own start. A removal the deadline ends prints `left remote snapshot <name> at the deadline`. The closing row is `pruned N remote snapshot(s), M left[, deadline reached] (budget from <unit or this run>)`. A deadline stop is `ok`; a removal that fails otherwise fails the stage.

- **`backup drill`.** It takes `/run/gideon/drill.lock` for the whole run. A second drill names the holder and exits before touching the project. A newest set made before the repository cipher also refuses before any row, naming `gideon backup run --full` as the fix. Its local stages restore the newest complete set from staging into a throwaway project and check what comes back:

  - `teardown-before` removes any previous drill project. If it fails, the run writes a failed drill row with every check marked `skipped` and stops.
  - `prepare` writes the drill's Compose file and prepares its data directories and uploads.
  - `tarball` checks the secrets tarball's hash and age header, which must hold one recipient stanza per recipient the manifest names.
  - `verify` runs pgBackRest's own verification of the ciphered repository mounted read-only. A pass reads `verify: ok — pgBackRest repository verification reported status: ok; repository cipher aes-256-cbc`. The exit code must be zero, pgBackRest must report `status: ok`, and its inventory must report the required cipher. A failed verification gives the reported counts and omits individual file names.
  - `postgres` restores the set's own backup to its consistency point, with archiving off. On a GPU host the restored record is promoted, so it takes the writes the later stages make.
  - `counts` reports every table's restored rows beside the manifest's. The drill restores to the backup's consistency point and `backup run` counts a little later, so a worker or a user writing during the backup leaves a small difference. It reads `K table(s) drift from the manifest: public.chunks -120, …`, with the difference calculated as restored minus manifest. A table first written, or a month's partition made, in that window reads `absent from the restored database: …` or `restored empty: …`. None of these fails the row, which fails only when a database cannot be listed or counted. A drift far larger than a night's writing is worth a question, read against the Backup board.
  - `frontend` reports healthy when its migrations ran clean on the restored database.
  - `cas-walk` holds the set's store listing to its manifest pin and hashes every object it names against its name in staging's copy. A version-1 set has its own copy re-listed and held to that listing first. It then holds every object the restored `documents` rows name to the listing. The row reads `walked N object(s) (B bytes), every object hashes to its name; D document row(s) name objects the set holds; S s`. A failure names the first ten objects or document ids, and §4 holds the repair.
  - `retrieval-read` reads one chunk from the restored database and cuts its text from the set's copy of the document's canonical text by its offsets. It holds the hash of that text to the chunk's own. The row names ids, characters, and tokens, and not the text. A restored record with no chunk yet passes saying so.
  - `put-back` brings the restored record to this release's migrations and copies the set's two index snapshots into the drill's directories; a store the set holds no snapshot of is named and passes. When the record holds a live generation, the drill takes the engine lock, waiting up to two hours for a holder or an active nightly evaluation, and starts its relays and `gideon-api`. Its first waiting line names what is blocking it. It then starts the two stores, sends one fixed question over them while they are empty, and requires the search-unavailable reply. It puts both indexes back and levels them with the record, as `restore`'s `stores` row does, and prints the same clauses. A live generation the level step demotes fails the row: run `gideon backup run --full`, then `gideon backup drill`. If the holder or nightly is still running when the wait ends, the drill records `checks.put_back` as `refused`. On a no-GPU host the row passes reading `skipped`, and neither this stage nor the next runs.
  - `served-turn` asks the fixed question through `/turn` as the eval identity and passes when the answer ends `complete` with at least one rendered citation in the drill's `turn_log` row. The row names the end word, the citation and passage counts, and the seconds from the stores' start, never the question or answer. The search-unavailable reply here fails with the fix `gideon backup run --full`; any other failure with `gideon engine verify`, then the drill again. A restored record with no live generation passes saying there is no turn to serve.
  - `teardown` removes the drill project. A drill killed before it leaves its relays attached to production's two networks until the next drill's `teardown-before` removes them.

  - `protected` runs when `teardown-before` and `teardown` both passed, even if a local check failed. A bad local set makes the off-box check especially important. The push tests permissions. This pass tests recovery through `backup.target.protected_path` without writing a marker or trying to modify a copy.

    1. `select` reads `backup.target.protected_path` and picks the newest complete dated snapshot across all copies. If several copies hold it, the first by name supplies it. The age comes from the snapshot's UTC label. `space` measures the whole snapshot with a dry run and requires twice that many bytes free on the drill volume to leave room for the restore.
    2. `fetch` clears the side tree and reads every file into `/data/drill/protected/` with rsync's checksum comparison. `set` checks that `push.json` names both the selected snapshot and the newest complete set in that tree. This prevents a damaged newest manifest from silently sending the drill back to an older set. The set must use the ciphered repository. `settle` restores ownership and modes so the containers can read the fetched files, and closes `/data/drill/protected/` itself to other accounts at the staging directory's mode, as a restore's fetched copy is.
    3. `tarball` checks the fetched secrets tarball. `manifest` checks each root against the fetched manifest, including the uploads and index snapshots, the immutable repository files and the store listing. A mismatch names only the root because a relative path can contain a user's file name.
    4. `verify` mounts the fetched repository read-only at the path pgBackRest expects and checks its status and cipher. `postgres` restores into a fresh directory. `counts` checks the restored tables and `cas_walk` hashes the fetched store objects and checks the restored document references. The pass starts only Postgres. It takes no engine lock because it starts no frontend or search service, restores no index and serves no turn.
    5. The first failure stops the checks. From `fetch` onward, `teardown` takes down the project if the pass wrote its Compose file and removes the side tree and scratch data. If teardown also fails, the row keeps the first failure so its fix stays visible.

    The `protected` row has seven states. Only `ok` proves a restore from the target.

    - `unset` passes without contacting the target because the key is absent. Set the key as described in docs/runbooks/office-services-setup.md §3 to test recovery off the box.
    - `ok` means the protected checks and cleanup passed. Read the snapshot and set labels to see exactly what was restored.
    - `not-run` means a local teardown failed. Correct the teardown refusal before retrying, because the two restores share the drill project.
    - `unreadable` means the login could not list the copies or the listing was invalid. Check the configured path and SSH read access as described in docs/runbooks/office-services-setup.md §3, then run `gideon backup drill` again.
    - `no-copy` means no copy contains a complete snapshot. Check the schedule in docs/runbooks/office-services-setup.md §3. Confirm that the target copies the live directory after a finished push, wait for that copy, then run `gideon backup drill`.
    - `stale` means the newest protected snapshot is older than 36 hours. Check the nightly push and the target's schedule in docs/runbooks/office-services-setup.md §3. Then run `gideon backup drill` after the next copy of a fresh push.
    - `failed` names the failed check. For a damaged or inconsistent set, run `gideon backup push`, wait for the target's next protected copy, then run `gideon backup drill`. A push alone leaves the protected snapshot unchanged. If the set predates the cipher, run `gideon backup run --full` before pushing so the next copy holds a ciphered set. For a space refusal, free the required bytes on the drill volume. For a tool, project or teardown failure, follow the row's fix and retry the drill.

    A failed local drill, protected pass or audit write makes `gideon backup drill` exit 1. The scheduled unit then fails even if the local checks passed. A protected failure alone leaves the local `result` at `pass`, so read the `protected` row in `gideon logs backup-drill` to find the cause.

  - `audit` writes the drill's row, which carries the walk's object count, each stage's seconds, the put-back's store and level clauses as data, and the turn's codes and counts beside the drill's `duration_s`. When an engine-lock refusal is the only failure and teardown passes, the result is `failed` and the row also records `refused_lock` as `engine` and `retry_at` as the next 04:00 office time. The printed row gives that date and time.

    The `backup_drill` row keeps `result`, `checks`, `seconds`, `duration_s` and `retry_at` local so the protected pass cannot change the engine retry or the local timings. Read `protected.state`, `protected.snapshot_label`, `protected.snapshot_age_hours`, `protected.set_label`, `protected.checks`, `protected.seconds.fetch`, `protected.seconds.total` and `protected.fetched_bytes` for the second pass. Checks read `pass` or `failed` only where attempted. Missing readings are null. Check names use underscores, as in `protected.checks.cas_walk`. Older rows without `protected` describe only the local drill.

- **`backup drill --retry`.** The GPU host's timer runs this check at 04:00 office time. It reads the newest drill row and queues the scheduled drill only after an engine-lock refusal and when neither the nightly evaluation nor a drill is running. The scheduled drill writes its own row. If it is refused again on the engine lock, the timer tries again the next night. Read the check's rows with `gideon logs backup-drill-retry`.

- Every refusal and failed row ends with the command that fixes it.

## 4. Restoring

A restore returns the box to a backup set's state: its file roots, Postgres, and the derived stores' indexes. It verifies the whole source while the stack still serves, so nothing live stops before the set is known to be whole.

Before a restore, an upgrade, or `gideon upgrade --rollback`, run `gideon matters hold --list` and save the list outside the database, taking it again right before each one so it holds every hold set since the last. Restoring a point before a hold removes its audit row along with the hold, leaving no trace of either. If the server cannot answer, use the office's own record of litigation holds as the authority.

On the build box, a computer systems administrator restores real user data outside the agent session and shares only IDs and counts with the session.

`gideon restore --from staging` restores the newest local set, while `--from target` first fetches a snapshot from the target into a side directory. That copy is verified and re-owned before anything live is touched.

If the target's live backup directory was emptied, have the target's administrator recover it from a protected copy using the target's own recovery tools. Recover the dated snapshot directories, with their `push.json` files, under the configured `backup.target.path`. A protected pass of `ok` proves the box could fetch the named snapshot and restore its database. The drill leaves the live directory untouched, so `gideon restore --from target` still needs the administrator to recover it before it can select and verify a snapshot there.

Without `--at`, `--from target` means the newest *complete* snapshot, chosen before the restore's own safety push. It is therefore older than the newest push whenever that push did not finish, as when a box died mid-push. Read the `select:` row before anything stops: it names the chosen snapshot's `archive_through` and then every newer unfinished snapshot as `N newer unfinished snapshot(s): <label>, ...`.

To hold a bound, pass `--at`, which refuses a time past the newest complete snapshot's boundary rather than going back further. With `--at <ISO time>`, Postgres returns to that instant along the archive's kept history, following the timeline switches made by earlier restores; a naive time is office-local.

From staging, a point-in-time restore takes the newest complete set finished by the instant whose backup reaches the archive's latest timeline. The `select:` row names the set, its backup and timeline, the latest timeline, and every newer set passed over with its reason.

A set made before the repository cipher is reported as `set <label> predates the repository cipher (made by release <release>).` at `select` from staging, among the sets passed over when another set can reach the requested instant, or at `fetch` from the target before the registry seed, re-ownership, or any read of the fetched repository. Restore it from the checkout of the release that made it, following section 9.

A backup past a fork sits on a branch an earlier restore abandoned, so `gideon restore --from staging --set <label>` restores that set to its own boundary, the end of its branch. An instant on an abandoned branch comes back as the fork's state, the state the earlier restore returned to.

If no set finished by the instant reaches the latest timeline, the restore refuses at `select` before anything stops, naming `gideon backup run --full` and a retry with an `--at` after it or no `--at`. Every point-in-time bound is a recorded archive boundary rather than a clock: a time the sets cannot reach refuses and names the bound.

The frontend's uploads root is then also overlaid from every complete set in the same source finished after the restored one, oldest first. Files the live root lacks are added and the newer version of any it holds is written, with nothing deleted, so the frontend's audit log is the newest copy's. The `files:` row reports it as `data-bulk-openwebui: added or rewrote N file(s) (with <label>, ...)`. What each restore reaches and costs is stated in §7's table.

While the `gideon-ci` sibling stands, run `sudo python3 -m tools.cistack down` first, because its relay holds production's Compose network and the restore's stop cannot remove the network while the relay is attached.

The restore sequence starts with a `pre-restore-<ts>` set, which it also pushes for `--from target`, so a mistaken restore is itself recoverable within retention. It takes that set only when the whole stack is running; a partially running stack refuses.

The safety push's prune keeps the selected target snapshot, including when its age exceeds `backup.remote_days`. If the push finishes with a failed protected reading, the pre-restore row reports that state and recovery goes on to fetch the selected snapshot. A failure of any of the push's other stages stops the restore before fetch.

Restore verifies every inventoried file and runs pgBackRest's `verify` while the stack still serves, then stops the stack and, on the build box (TNMD-FDO's host declared to make the acceptance VM), the host registry.

A repository that the passphrase does not open can fail with `pgBackRest info reports an unreadable repository (status code 99). A wrong repository passphrase can cause this result.` The passphrase proof can also refuse `backup run` at `secrets`. In either case, check `/etc/gideon/secrets/pgbackrest_repository_passphrase`. Put back the exact file from the newest complete set of that repository, using its age-sealed tarball and the extraction in section 5. For a local set the box's identity can open the tarball. An empty, missing, or replaced file cannot open the existing repository even when Postgres still archives with its earlier value. Re-run `gideon apply` to render the restored file into the container, then retry the refused command. When `restore` refuses at `verify` because the set's repository does not open, as on a rebuilt box whose first apply minted its own passphrase, run `gideon render` in place of apply, then retry the restore: apply would open the box's own fresh stanza under the restored value and fail at `stores`.

A target restore moves live staging aside to `/data/backup-staging.replaced-<label>` when it installs the fetched copy. A refusal at `files`, `postgres`, or `stores` keeps that tree because it holds the only local copy of the pre-restore set and the WAL archived during `verify`. The refused row names the tree. The one exception is a `stores:` row refused because its own record could not be written: everything is restored by then and the tree already removed, so that row names each directory it removed. A refusal after the fetch but before the fetched copy is installed leaves `/data/backup-staging.fetch-<label>`. The next successful restore from either source removes every such replaced and fetch tree and names each in its `stores:` row.

The file roots are restored in place, but the checkout copy stays in the set, so clone the tag the manifest names. The `files:` stage keeps the rendered Postgres env file so the `postgres:` stage can still open the repository. What the making box's `gideon` owned is re-owned to this box's `gideon`, read by name, and every other id is kept. A set made before `v0.1.79` records no ids and is re-owned by the numbers it holds; its `next` row then says provision re-owns the managed `/data` directories, and its first `Next:` line names `host provision`, before the apply.

The command then restores Postgres and brings back the store tier, Postgres and the two derived stores, to prove the cluster promotes. It puts the stores' indexes back from their snapshots and levels them with the record: an index generation short or absent in either store goes back to `building`, while a live one held whole in both gets its aliases. Matter search returns once apply has checked the restored `matters` generation against the document record and made it live. The restore writes its row and ends with **the frontend and ingress down and the store tier running, and on the build box the host registry**.

On a host that is not the build box but whose `gideon-registry` is still active, a former build box, restore refuses before any stage. Stop and disable the unit, or declare the host with `host provision --build-box`, then retry. It then prints:

- `Secrets:` says either *the secrets on disk are the set's*, for a restore on the box that made the set, or *not the set's (a rebuilt box)*. In the latter case, decrypt the tarball with the office's age identity: `age -d -i <identity file kept off-box> <set>/secrets.tar.age | tar -x -C /etc/gideon`.
- `Next:` lines, one command each, in order: `gideon apply`, then `gideon index build <collection> --lockfile <label>` for each generation the restore sent back to `building`, `gideon index promote <generation>` for each of those that was live, and `gideon backup run --full`.

**After every restore, before apply**, run `gideon host provision --only roots-wall`. Restore sets each managed `/data` directory it copies or installs to the mode provision declares, whatever the set recorded. The command checks access under both roots without changing them. If a row fails, follow the fix it prints and [docs/runbooks/install-upgrade.md §4](install-upgrade.md#4-re-runs-and-refusals).

After `gideon restore --from target`, check the `stores:` row for the directories it removed. A `backup-staging.fetch-<label>` or `backup-staging.replaced-<label>` directory that remains is already closed to other accounts: the fetch sets its directory to the staging directory's mode, and the swap closes live staging before it moves it aside. Keep the replaced copy until you verify recovery, then remove both directories. A directory an earlier release left open fails `roots-wall`. Follow [docs/runbooks/install-upgrade.md §4](install-upgrade.md#4-re-runs-and-refusals) and repeat the check.

After `apply`, compare the new list with the saved record. Set any missing holds again. Restoring a point between a hold's start and its release brings it back. Confirm each extra hold's release with the office before lifting it.

`gideon upgrade --rollback` restores holds as of the pre-upgrade backup, so a hold set after the upgrade is missing afterwards and only the list taken right before the rollback names it. If the previous release lacks the command, keep that list and set its missing holds once the upgrade succeeds on retry. Earlier releases without holds delete no matters by age.

For the content-addressed store, restore compares the set's pinned listing with the live names and adds only objects the live store lacks, hashing each object it adds against its name. It never replaces a live object of that name, even when its size differs, and never deletes a live object. The `files:` row reports `data-bulk-cas: added N object(s), M left out`.

A point-in-time restore past the chosen set's archive boundary also adds missing objects from the newest complete set in the same source that pins this store. If neither set pins the root, restore prints `data-bulk-cas: the set predates this root; the live store is left as it is` and runs no store copy.

An object the set cannot supply whole is left out while restore finishes, and a `Store:` line after `Secrets:` names the first ten left-out names. An office's computer systems administrator (CSA) takes each name, obtains its original bytes from the source, and writes those bytes again through the service that stored it.

After restore, this one command prints the whole list of names the set has that the live content-addressed store still lacks. Replace `<label>` with the later label named in the `files:` row, if present, or the restored set's label:

```bash
sudo bash -s -- '/data/backup-staging/sets/<label>/data-bulk-cas.listing' <<'SH'
set -euo pipefail
listing=$1
live=$(mktemp)
trap 'rm -f "$live"' EXIT
cd /data/bulk/cas
find . -regextype posix-basic -type f -regex '\./\([0-9a-f]\{2\}\)/\([0-9a-f]\{2\}\)/\1\2[0-9a-f]\{60\}' -fprintf "$live" '%f\t%s\n'
LC_ALL=C sort -o "$live" "$live"
LC_ALL=C join -t $'\t' -j 1 -v 1 "$listing" "$live" | cut -f1
SH
```

When `backup drill`'s `cas-walk` names an object whose bytes do not hash to its name, the damaged file is staging's copy at `/data/backup-staging/data-bulk-cas/<first two>/<next two>/<name>`. For a version-1 set, it is the set's own copy at `/data/backup-staging/sets/<label>/files/data-bulk-cas/<first two>/<next two>/<name>`. Remove that path first, because the next `backup run` never rewrites an object already in the copy, so a damaged copy is pinned by every later set until its path is gone.

Then hash the live object with `sudo sha256sum /data/bulk/cas/<first two>/<next two>/<name>`. Where the sum is not its name, move that path aside and write its bytes again from their source, since the store leaves an existing object of the same size untouched. Alternatively, return the whole system to a set that holds it whole with `gideon restore --from staging --set <label>`. Then run `gideon backup run` and re-run `gideon backup drill`.

When `cas-walk` names document rows whose objects the set lacks, the store lost them before the set was taken. Write each document's bytes again from its source, then run `gideon backup run`.

For the two derived stores, the `files:` row puts their snapshot directories back as the set holds them. Once the store tier is healthy, the `stores:` row recovers each Qdrant collection from its newest snapshot file, creating an absent collection or overwriting a present one, and restores each OpenSearch index from the newest repository snapshot over any live index of the same name. The row reads `qdrant: N collection(s) recovered in S s; opensearch: N index(es) restored in S s`.

A store whose directory in the set holds no snapshot reads `<store>: no snapshot in the set`. A set made before the directories joined the set reads, in the `files:` row, `data-fast-qdrant-snapshots: the set predates this root; the live directory is left as it is`, and the same for OpenSearch's, with nothing recovered for that store.

The restored indexes are those of the set's last full run, so they may be up to a week older than the restored database: a document stored since that run is in the database and not yet in the indexes, and a Qdrant collection's aliases are not in its snapshot. A refused recovery fails the row with the store's logs command and leaves the tier running.

For uploaded matter documents, `level <name>: live -> building, held (opensearch N, qdrant M), points checked at apply` in the restore's `stores:` row means both stores hold the generation. The counts show how many search points each store holds. Restore keeps the generation out of service because those totals alone cannot show which documents the restored record still assigns to each matter. If either store lacks the generation, apply first creates the missing index or collection.

On the next apply, `matters <name>: made live; points:` in the `stores:` row introduces the check's counts. A `short` document has fewer points than expected in at least one store. An `over` document has too many in at least one. Apply marks both for indexing again. The `deleted` counts show how many points apply removed from each store, including points for documents the record no longer assigns to a matter. The `asked` count tells you how many jobs apply requested, so a document may still be processing when search returns.

If the row says `held, points unchecked`, matter search stays unavailable. Apply starts the other services and reports the failure at `verify`. Corpus research and General remain available while you follow the printed fix and run apply again.

A set made before a secret rotation restores the older value, so after that `apply`, run `gideon secrets rotate <name>` for every secret rotated since the set was made (the install runbook's rotation step, `v0.1.40`).

When Postgres does not answer and its files are what is damaged, stop the whole stack with `sudo docker compose -f /etc/gideon/rendered/compose.yaml down` and run `gideon restore --from staging --archive-end`. It replaces Postgres alone, from the newest complete local set whose backup the archive's latest timeline descends from, and replays the local archive to its end. This reaches the stop less at most 300 s (`archive_timeout`), where a bare restore of the same set stops at its 01:00 boundary.

Every file root, the content-addressed store, the live indexes, and the secrets on disk are left in place. The `verify:` row checks the pgBackRest repository alone, `files:` reads skipped, and the `Secrets:` line says the secrets on disk are the live box's, with nothing decrypted, since the replayed record carries every rotation up to the archive's end. A running cluster that answers refuses; use `--at` or the bare form while it does.

The `stores:` row and a `Reached:` line after `Secrets:` name the last replayed commit's instant, the WAL position, its segment, and the archive's newest segment. A replay short of that segment by N means the archive has a gap there, and the newest set's boundary, by the bare restore, is the fallback.

What was written after the reached instant has no row afterwards, so nothing that reads the record reaches it. An upload written after that instant must be uploaded again. A store object from that span must likewise be written again from its source, as for a left-out object above. A generation promoted in that tail goes back to the record's live generation, whose aliases the level step repoints, and `gideon index promote <generation>` is run again. A generation whose row was created in that tail is not in the record at all: `gideon index report` lists the record's generations, and a name a store holds beyond them is that generation's. Run its `gideon index build <collection> --lockfile <label>` again to converge on the same name and resume it, filling what the stores lack and removing nothing they hold.

## 5. Total-loss recovery (a rebuilt box)

This sequence rebuilds GIDEON on a replacement box from an off-box snapshot, and its order follows from what each step needs. The first apply comes before the restore because the restore's one-off Postgres container runs from the rendered Compose file. The repository passphrase goes back before that apply so the container can open the fetched repository. The rest of the old secrets go back before the second apply, because the restored databases carry the old role passwords and those secrets must be in place before anything connects.

1. Install the supported Ubuntu Server release, then run `sudo python3 -m gideon host provision` to print a **new** backup keypair and a **new** age identity. Authorize the printed public key on the target. Do not replace the password manager's identity with the new one: step 4 brings the set's `backup_age_recipient` back, so every later set is sealed to the **old** office identity again and the new one opens nothing (the custody line below is the check).

   The rebuilt box also mints its own **new** box identity, which opens none of the earlier sets, since they open here with the office identity alone.
2. Write `site.yaml`, place the certificate, CA root, and supplied secrets, then run `gideon preflight`.
3. Before the first apply, take `secrets.tar.age` from the newest complete set in the newest complete target snapshot. Its `push.json` names the set in `newest_set`. For a restore from a different snapshot, use that repository's tarball instead. For a plaintext set, follow section 9 and its release's recovery procedure. For a ciphered set, decrypt the tarball on the CSA's machine with the **old** office identity from the password manager and extract just `secrets/pgbackrest_repository_passphrase` into a private directory:

   ```bash
   set -o pipefail
   age -d -i "<office identity file>" "<set>/secrets.tar.age" | tar -x -C "<private directory>" secrets/pgbackrest_repository_passphrase
   ```

   Place the extracted file at `/etc/gideon/secrets/pgbackrest_repository_passphrase` on the rebuilt box as `root:gideon` with mode 0440. The office identity stays off the box. Remove the CSA's temporary extracted copy after placement. Run `gideon apply`. It keeps the placed passphrase because generated secrets are minted only when absent, and generates the remaining absent secrets. The fresh stanza and the fetched repository then use the same key.

   On the build box, run it from a checkout at the release tag named in the manifest of the set step 4 will restore, since it renders the Compose file the restore's one-off Postgres container runs from. If the backup was taken after Postgres first started with a limit of 200 connections, or if `--at` or `--archive-end` will replay the archive past that start, use a checkout that sets `shared_buffers=6GB`, `effective_cache_size=12GB`, and `max_connections=200`, regardless of the manifest's tag. Postgres stops recovery if its connection limit is below the value recorded in the backup or replayed from the archive. The `gideon` command always runs the release in `/opt/gideon`, so put the chosen checkout there and keep it for step 4: the restore's `stores:` stage starts Postgres from the Compose file it renders from that tree.

   On the build box, Postgres first started with a limit of 200 connections at 2026-12-12T09:19:10.471709Z, and the first affected backup set is `20261212T091951Z`.

   This apply stops at `registry` with a failed row naming each built image (`docs/runbooks/built-images.md §3`), which is expected because those images exist only in the registry step 4 brings back. The rendered files and fresh secrets are already written, and no service or timer has started, so no nightly runs before step 4 and its `pre-restore` row reads `skipped (stack not running)`.
4. Run `gideon restore --from target`, with `--at` if needed, on the running fresh stack. Its `pre-restore` row reads the fresh-stack skip because a stack holding no set has nothing a safety set would protect. If the 01:00 nightly ran between steps 3 and 4, the stack holds a set and is not fresh, so its pre-restore push refuses against the office's earlier snapshots. In that case, stop the stack first with `sudo docker compose --project-directory /etc/gideon/rendered -f /etc/gideon/rendered/compose.yaml down`.

   On the build box, the CSA restores real user data outside the agent session and shares only IDs and counts with the session.

   Its `stores:` row puts the derived stores' indexes back from the set's snapshots, so they return with the restore rather than by a rebuild.

   On the build box, `fetch` probes the host registry for the Postgres image the rendered Compose file names. When that image is absent, it seeds `/data/registry` from the selected set's `data-registry` copy, verified against the set's inventory first, with nothing deleted, then restarts `gideon-registry` and probes again. Its row names the seed. If the row fails after the seed, it names the release the set records. Choose the checkout using step 3, run `gideon apply`, then retry the restore. The `stop`, `files`, and `stores` stages then stop the registry, return its root whole, and start it, so step 6's apply passes `registry`.

   A set recording a release whose `restore` has no seed fails at `fetch` with the snapshot already in `/data/backup-staging.fetch-<label>`. Copy that directory's `sets/<set>/files/data-registry/` into `/data/registry` by hand, restart `gideon-registry`, run the restore again, and remove the side directory after recovery, since that release's restore leaves it in place. A later release's successful restore removes any such directory it finds and names each in its `stores:` row.

   A `pre-restore-<ts>` set an earlier release took records an `archive_through` before its own backup's stop, so a restore of it ends recovery before consistency. Restore it only after its manifest's `archive_through` is corrected by hand to an instant after that backup's stop, as `pgbackrest info` prints it, and before the set's boundary commit, with the original manifest kept beside it.
5. Decrypt the set's tarball over the fresh secrets with the **old** identity from the password manager, because the restored databases carry the old role passwords and the old secrets must be back before anything connects.
6. Before `gideon apply`, a CSA reads the modes of the frontend's uploads directory and the staging directory by hand, whatever release ran the restore. This release's restore leaves both at the modes provision declares. An earlier release's restore may leave either wider.

   ```bash
   sudo stat -c '%a %n' /data/bulk/openwebui /data/backup-staging
   ```

   Expect `700` for the frontend's uploads directory and `750` for staging. If uploads reads wider, run `sudo chmod 0700 /data/bulk/openwebui`. If staging reads wider, run `sudo chmod 0750 /data/backup-staging`.

   Run §4's `gideon host provision --only roots-wall` check if the checkout has it. The step first shipped in `v0.5.9`. With an earlier checkout, run the check at the upgrade that follows recovery. Do not run an earlier checkout's `disk-layout` after reading the modes. Releases through `v0.5.8` declare staging at 0755 and would open it again. The upgrade's provision sets every row.

   Run `gideon apply`, then any `gideon index build` and `gideon index promote` the restore's `Next:` lines name. Follow with `gideon backup run --full` and then `gideon backup drill`.

For the corpus's court coverage after these steps, follow `docs/runbooks/release-files.md §11`.

**The custody line.** After a provision, after a total-loss recovery, and whenever the password-manager entry changes, a CSA derives the public half of the password manager's identity on their own machine with `age-keygen -y <identity file>` and compares it with `/etc/gideon/backup_age_recipient` on the box. A mismatch means new sets are sealed to a key the office does not hold. This check is made by a person, and no command enforces it.

## 6. The pre-upgrade backup

`gideon upgrade <tag>` takes a full, labelled set before an upgrade so rollback has the checkout and data from before the change. Its label is `pre-<tag>`, or `pre-<tag>-<timestamp>` when an earlier attempt that did not cross the checkout left the plain label behind. The rollback command, `gideon upgrade --rollback [<tag>]`, restores that set with `restore --from staging --set <label>` and re-applies the previous release (`install-upgrade.md`).

The `--set` form addresses a set by its label and restores Postgres from that set's own backup to its own archive boundary. Since the set is a full one, it also restores the derived stores' indexes from the snapshots it took before the upgrade. Once the set is the newest one, no `--at` can express that restore; the form is refused with `--at` or `--from target`.

Between `wrappers` and `restore`, rollback runs the previous checkout's render so its repository path and cipher match the set. The row reads `render: ok — render completed`, `render: ok — skipped (already restored by the earlier run)`, or `render: ok — skipped (the new release never applied)`. A render refusal stops before restore. If rollback stopped after checkout and before restore, correct the refusal, run `sudo python3 -m gideon render` from the checked-out release, then run `gideon upgrade --rollback` again with the same tag if one was given. The previous release may go straight to restore, and the rollback record still says that restore is pending.

After a rollback, Postgres runs on a new timeline, so an `--at` earlier than the rollback's boundary follows the kept history and reaches no later than the rollback's target state. The `--set <label>` form restores the rolled-back branch to its own end and is also the by-hand rollback when `upgrade --rollback` finds no pre-upgrade set to work from. For a manual `--set` restore of a backup taken after Postgres first started with a limit of 200 connections, use a checkout with the three server settings described in the recovery steps above so Postgres can complete recovery.

As before a restore, run `sudo python3 -m tools.cistack down` first while the `gideon-ci` sibling stands. A labelled or pre-restore set does not expire the repository's retention on its own; only the nightly run does.

## 7. What a failure costs: recovery point and recovery time

**Recovery point** is the newest archive boundary, or the archive end, a failure's recovery reaches, stated as the worst-case committed work lost; **recovery time** is the time from the first recovery command to the first answered turn.

The figures below are what the design delivers today, each proven by a dated record or named unproven with its drill, and a tighter target needs a separate change. Detection is outside every recovery time, and no outside check pages when the box stops. Every record names its date, size, and release, since a figure is read against its size.

| Failure | Recovery point | Recovery time | Procedure | Proof |
|---|---|---|---|---|
| A database error while Postgres answers (a bad migration, a wrong delete) | The pre-restore set's boundary, taken after its own backup, bounds a point-in-time restore to any instant before it, reached from the earlier set's backup and the archived WAL. The work after the chosen instant is discarded by choice, and nothing else is lost. | 2,084 s (35 min): the pre-restore set 554 s, the restore's other stages 1,220 s, the apply 305 s, the turn 3 s | Follow §4: run `gideon restore --from staging --at <instant>`, then `gideon apply` and any `gideon index build` and `gideon index promote` its `Next:` lines name. | A timed run on 2026-10-28 over a 62.3 GB set reached an instant past an earlier restore's promotion with no full backup between, at `v0.3.189`. |
| A damaged cluster that does not answer | The archive end is the stop less at most 300 s (`archive_timeout`), with 3 s measured. When the archive has a gap, the bare restore reaches the newest complete set's boundary. | 1,237 s (21 min): the restore 919 s (the repository's verify 880 s of them), the apply 313 s, the turn 4 s | Follow §4 with the stack stopped first: run `gideon restore --from staging --archive-end`, then `gideon apply` and `gideon backup run --full`. | A timed run on 2026-10-22 used a 69.6 GB set at `v0.3.183`. |
| A lost derived store's index (Qdrant, OpenSearch) | The newest full run's index snapshot is up to a week behind the record and is then levelled with it. | 1,523 s (25 min) from the restore's start to a query answered through each alias, before the apply: the pre-restore set about 629 s, the repository's verify about 703 s, and the stop to the restored and levelled stores about 178 s, with Qdrant's put-back 17.5 s and OpenSearch's 114.5 s. The apply took 157 s more. The monthly drill times the same put-back and a served turn from its stores' start: 148.2 s and 360.7 s on 2026-12-02. | Follow §4 for the `stores:` row's put-back and level step, then run the `Next:` lines' `gideon index build` and `gideon index promote`. | A timed run on 2026-11-20, at `v0.3.201`, deleted both stores' copies of the live 2,619,450-point generation and restored them from a 106.3 GB set. The level step returned both aliases, and a query answered through each. The drill on 2026-12-02, at `v0.4.15`, put the same generation back from set `pre-v0.4.15` and answered its fixed question with 53 rendered citations. |
| Lost content-addressed store objects | Staging's store copy supplies every object the newest complete local set's listing names. An object stored since is written again from its source (§4's listing command). | The put-back takes seconds per missing object. The whole store's put-back, 777,275 objects, ran inside a restore of at most 1,733 s and is not timed on its own; that bound also holds the copy of the 229.2 GB snapshot to the target. | Follow §4 for the `files:` row's `data-bulk-cas` clause and the listing command. | The clean-VM full restore on 2026-11-24, at `v0.4.0`, put the whole store back from a 229.1 GB set, every listed object added and none left out. |
| A lost box or `/data` volume (staging shares the volume) | The newest finished push is a day behind by design; two days have been observed while pushes overrun. | At most 1,823 s (30 min) from §5's step 4 to the stack healthy on a VM with no GPU: the restore at most 1,733 s, the snapshot's copy to the target included, then the secrets and the second apply 90 s. No turn was answered, since the VM has no GPU. The model weights' fetch and a replacement machine's arrival stay outside the figure. | Follow §5. | A timed clean-VM full restore on 2026-11-24, at `v0.4.0`, used set `20261124T070000Z` (229.1 GB) with the content-addressed store in it. The whole form, the VM's build and provision included, took 3,918 s, and the stage times are the transcripts' write times. |

For a damaged cluster, stop the whole stack first so the `pre-restore` stage skips, because a partially running stack refuses. The `--archive-end` form replays the archived WAL past the newest complete set's boundary to the archive's newest segment, so the recovery point is the stop less at most the 300 s `archive_timeout`. The bare restore stops at the set's boundary, up to a day behind for the 01:00 run.

The timed run on 2026-10-22 stopped the whole stack at 00:41:24 UTC and reached the last commit at 00:41:20, 3 s before it, with its `Reached:` line naming the archive end reached. It verifies the pgBackRest repository alone and puts back no file root, so it is faster than a bare stopped-stack restore of the same set (1,165 s and 1,193 s on 2026-10-21, before the apply).

After any restore, `--at` follows the kept timeline history and needs no full backup first. Run `gideon backup run --full` at once after every restore's apply to maintain retention and the incremental backup chain. With `--at` from staging, the command refuses at `select` before anything stops when no set finished by the instant can reach the latest timeline.

A pre-restore set this release takes records its boundary after its own backup and restores as any other set. A `pre-restore-<ts>` set an earlier release took is restored only after §5's hand correction of its `archive_through`, with the original manifest kept beside it.

For a lost box, the model weights' fetch and a replacement machine's arrival are outside the recovery time. Staging shares the lost volume, so only a finished off-box push supplies the recovery point: nightly pushes are a day apart by design, but overruns have left the newest finished push two days behind. A push that did not finish does not count, and a target restore's `select:` row names the snapshot it takes (§4).

## 8. Reseeding the lexical store

Reseed when `apply` reports that the turn reader cannot sign in or cannot read a served generation, or when a release note calls for reseeding to load changed users, roles, or mappings. OpenSearch, the lexical store, loads its rendered security files only when it first starts with an empty data directory. Reseeding snapshots the live indexes, starts OpenSearch on a fresh directory, and restores the indexes there. For a lost OpenSearch data directory, see [the restore procedure in section 4](#4-restoring) and [the recovery point and time in section 7](#7-what-a-failure-costs-recovery-point-and-recovery-time).

A timed run on 2026-11-29, on the tree after `v0.4.6`, kept OpenSearch down for 134.1 s: its first start on the empty directory took 17.4 s, and the put-back of the live 2,619,450-document generation, 4,769,450,665 bytes (4.8 GB) of primary index data, took 114.6 s. The whole command took 136.1 s. A rollback after a run interrupted during its put-back took 18.8 s. The data volume needs room for a second copy of the indexes while the original directory is set aside. The command checks free space before and after the snapshot because the repository can share the data volume.

Once GIDEON is in use, run this procedure during an [announced maintenance window](install-upgrade.md#2-upgrading-gideon-upgrade-tag). The command raises its own unavailability banner before it stops OpenSearch and clears the banner on exit. If the frontend cannot answer, the announcement sync timer reconciles the banner when it is reachable again.

1. Run `gideon index reseed`. If you run GIDEON from a separate checkout, use `sudo python3 -B -m gideon index reseed` from that checkout.
2. Read `reading` for index counts, primary bytes, and free space. The `snapshot` row confirms that the newest snapshot is complete and contains the indexes just listed. The `stop`, `swap`, `start`, and `recover` rows show the handoff to the fresh directory and the index recovery. For an empty store, `snapshot` and `recover` report that they were skipped.
3. Check `compare` for matching document counts and alias targets and a successful turn reader sign-in. The `remove` row confirms deletion of the old directory, `clear` reports announcement cleanup, and `summary` gives the downtime from stop through verification. Follow the `Next:` line to run apply.

If a refusal names rollback or a stopped run leaves `/data/fast/opensearch.reseed-aside`, run `gideon index reseed --rollback`. For a run from a separate checkout, use `sudo python3 -B -m gideon index reseed --rollback` from that checkout. Rollback puts the old directory back and starts OpenSearch. Check `verify` for the service user's sign-in, index counts, and aliases. The discard directory is removed after verification. If rollback is interrupted, repeat the rollback command. Its `Next:` line gives the command for a fresh reseed attempt.

If `remove` reports that reseeding is complete and cleanup is pending, repeat the bare reseed command to finish removing the old directory. If a refusal leaves the original directory in place, follow the fix on the refused row before retrying.

While the old directory is set aside or the discard directory is left from a rollback, production `apply`, `secrets rotate`, `index build`, `corpus install`, `index promote`, and `index gc` refuse. So do `upgrade --rollback` and a full `backup run`. Finish the reseed rollback before retrying them. Restore waits until the old directory is back at its original path.

## 9. The switch to encrypted database backups

The upgrade that first enables the cipher takes its pre-upgrade set in `/data/backup-staging/pgbackrest/`. Its apply creates `/data/backup-staging/pgbackrest-cipher/` and begins archiving there. Run `gideon backup run --full` as soon as the upgrade succeeds. Until the full set finishes, the pre-upgrade set is the newest restore point. The next nightly run takes a full if the repository is still empty.

The plaintext repository receives no more writes while the ciphered release runs. The nightly prune removes it once no remaining complete local set inventories `pgbackrest`, normally `backup.local_days` after the switch. Each push carries it by hard link until then. The last target snapshot holding it ages out after `backup.remote_days`, and the target's protected copies can keep it for their own retention after that.

Restore a set made before the switch using the release in its `manifest.json` (`release` and `commit`). Stop the stack under its current Compose file, put that release in the install checkout, and run `gideon render` so the restore reads the plaintext repository. Restore by the local set label with `gideon restore --from staging --set <label>`, or from the target with `gideon restore --from target --at <ISO-time>` for the older set's boundary, following that release's recovery steps. For the pre-upgrade set, `gideon upgrade --rollback` follows this route itself (section 6). A rollback across the switch leaves the ciphered repository and passphrase in place for a later upgrade.

The repository passphrase cannot be rotated with `gideon secrets rotate pgbackrest_repository_passphrase` because pgBackRest cannot re-key an existing repository. Changing it means starting a new repository by hand. While the old repository opens, take and push a full set. During an announced maintenance window with backup jobs idle, stop the stack and set aside the old repository and its dependent local sets outside staging, keeping their store copy and sealed secrets with them. Remove the live passphrase file only after preserving the old one in a sealed set. Run `gideon apply` to mint a new passphrase and create a fresh repository at the ciphered path, then `gideon backup run --full`, `gideon backup push`, and `gideon backup drill`. The new backup chain begins at that full, so recovering earlier history requires the old repository and its matching passphrase.

The cipher protects file contents. A holder of the repository can still read file names, sizes, and times. The target must protect the other file roots and any remaining plaintext copies as well (docs/runbooks/office-services-setup.md §3).
