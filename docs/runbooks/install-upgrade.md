# Install, upgrade, and rollback

This runbook arrived with `v0.0.25`. An office's computer systems administrator (CSA) runs two shell entrypoints, `./install.sh` and `./upgrade.sh`, which are three-line wrappers over `python3 -m gideon install` and `python3 -m gideon upgrade`. Install runs the existing commands in order.

Upgrade takes a full backup set before changing the checkout, so rollback can restore the prior state. A backup set is everything needed to bring GIDEON back on a bare machine, taken as one unit with a manifest. Each install, upgrade, and rollback is recorded as an `audit_log` row that can be queried, rather than a log line. The acceptance section below records the clean-VM exercise by two CSAs and arrived with `v0.1.0`.

## 1. The receiving-office sequence

This sequence takes a new server through an office's first installation, from cloning the release to a working URL. The later commands run from that checkout, so cloning comes first. Provision runs before the site file exists and again after it is written, because the site-dependent steps are blocked until then. Preflight checks the office services before install runs the phases as one command.

### Before you begin

- **Operating system.** Use Ubuntu Server 26.04 on `x86_64`, because provision refuses any other release or architecture. Provision brings the box's host layer to its target state.
- **Packages.** Install `git` and `python3-yaml` with `sudo apt install -y git python3-yaml`. This is safe to run if they are already installed.
- **Login.** Sign in with the office's Linux server administrator account, which can `sudo` and will own `/opt/gideon`. Do not use root.
- **Hardware.** The reference profile `2x96v-256d` needs 2 × NVIDIA RTX PRO 6000 Blackwell (any edition), each with 96 GB VRAM, plus 256 GB RAM and a 4000 GB data volume. Preflight refuses a shortfall. Alternatively, declare a no-GPU host with `--no-gpu` at step 2. A no-GPU host runs no language model, so its chats do not answer, and it serves for rehearsing install, backup, and restore; preflight judges none of these figures on it.
- **One server.** GIDEON runs on this server as one Docker Compose project, and the chat page people open in a browser, Open WebUI, is one of its services. Open WebUI reaches GIDEON's other services by name over the project's internal network, where they publish no port, so it cannot run on another server. GIDEON uses one project on one server because an orchestrator such as Kubernetes would add a control plane and a networking model without adding anything GIDEON uses. The [frontend contract](../frontend-contract.md) lists what GIDEON takes from Open WebUI.
- **Download.** Apply brings the running stack in line with the site file and verifies it. Allow about 55 GB of model files at the first apply, including on a no-GPU host.
- **Office services.** Have the directory, DNS, backup target, certificates, and mail relay ready as described in [office services setup](office-services-setup.md).

Every step can be re-run. A refusal prints its fix and exits non-zero; make the fix, then run the same command again.

1. **Clone the release** to `/opt/gideon` using the office's server administrator account. Do not use root. Because `/opt` is root-owned, create and assign the directory to that account first, then clone the release. Run the later commands from `/opt/gideon`:

   ```bash
   sudo install -d -o <account> -g <account> /opt/gideon
   git clone --branch <tag> https://github.com/TNMD-FDO/GIDEON /opt/gideon
   cd /opt/gideon
   git -c gpg.ssh.allowedSignersFile=config/release-signers verify-tag refs/tags/<tag>
   git for-each-ref --format='%(tag)' refs/tags/<tag>
   git log -1 --format=%D
   ```

   Run the verification as the checkout's owner. If it succeeds, take the signing key's fingerprint from the line that begins `Good "git" signature for gideon-release with ED25519 key`. Compare it with the fingerprint TNMD's CSA reads or sends outside the repository when handing over the release images. The expected fingerprint is `SHA256:1YFQeEq2Jz/7kdmW4zkjXR3QBxvYQlqPUvnsYYD7rHw`. That copy rides the cloned tree, so it shows what to expect and confirms nothing; the handover's reading is the confirmation. The `for-each-ref` command prints the name signed inside the tag, which must be the release you cloned, since a tag name can be moved to an older release the key genuinely signed. The last command must print a line that starts with `HEAD, ` and lists `tag: <tag>` on that same line. A clone can land on a branch with the tag's name even at the tag's commit, in which case the line starts with `HEAD ->`. If verification fails, the fingerprint or the signed tag name differs, or the HEAD line fails the check, stop, install nothing from this clone, and tell TNMD. From then on, every `upgrade` verifies the next tag against the installed tree's `config/release-signers`.

   For `<account>`, use the Linux name of the office's server administrator account, the one `id -un` prints when signed in to that account. Do not use root or a GitHub account. `<tag>` is a release tag. For example, with login `csa` and tag `v0.3.0`, run `sudo install -d -o csa -g csa /opt/gideon`, then run `git clone --branch v0.3.0 https://github.com/TNMD-FDO/GIDEON /opt/gideon`. Tags are listed newest first in [`CHANGELOG.md`](../../CHANGELOG.md) and on the [repository's tags page](https://github.com/TNMD-FDO/GIDEON/tags).

   `upgrade` runs git as whoever owns the directory, so no root-owned file lands in the tree. Provision installs a root-owned `/usr/local/bin/gideon` wrapper that runs this checkout as root, so whoever can change the checkout can run code as root. Keep the office's sudo-holding server administrator account as the owner so that responsibility for the server can pass to another administrator without changing the checkout's ownership. The repository is public, so the clone and `upgrade`'s fetch need no GitHub account or credentials.

   When handing over responsibility for the server, keep the same account and transfer access in the following order. Provision disables SSH password sign-in, so changing the password alone would leave the departing administrator's SSH key valid. Provision also refuses root over SSH from any source, so an administrator signs in with the administrator account and uses `sudo`. The server's console is unaffected.

   1. Add the incoming administrator's public SSH key to the account's `~/.ssh/authorized_keys`.
   2. Have the incoming administrator sign in with that key to confirm access.
   3. Remove the departing administrator's public key from the account's authorized keys.
   4. Change the account's password, which `sudo` asks for.
2. **Provision the host**. The command prints one line per step. The first run prints the backup public key and the age identity **once**. The age identity opens the backup set's sealed secrets, so store it in the office password manager before going on (`backup-restore.md` §2). If a `reboot-required` row names the NVIDIA driver or a kernel, reboot, then run provision again until every step reads `ok`. The `csa-accounts` step refuses until two accounts that can `sudo` each hold a working public key in their `~/.ssh/authorized_keys`, because it then turns off password and root sign-in over SSH; a commented-out or cut-short key does not count. For a failed `roots-wall` row, follow §4.

   The `wait-online` step (new in `v0.0.25`) makes the boot-time network wait accept any one link online, so a box with an unplugged second port no longer boots with a failed unit.

   Once provision has run, `gideon <command>` from any directory runs `sudo python3 -m gideon <command>` from `/opt/gideon`. The lines through this step keep the long form, the only form available before it. Every later line names the installed command unless it says why the run has none.

   ```bash
   sudo python3 -m gideon host provision
   ```
3. **Write the site file** at `/etc/gideon/site.yaml` from `config/site.example.yaml`. Place the supplied secrets as described in `office-services-setup.md`.

   The build box is TNMD-FDO's host declared to make the acceptance VM. On the build box, `gideon registry mirror` pulls the release's images into its loopback registry. The release registry at `v1.0.0` settles where a receiving office pulls its images from.

   Three lists in the site file decide which networks may reach the server. In `lan_cidrs`, list the office's own networks in canonical IPv4 form, with the network address followed by the prefix length, as in `192.0.2.0/24`. The list may cover at most 65,536 distinct addresses. GIDEON refuses the file if an entry is an IPv6 range, repeats another entry or has a prefix length of zero (`/0`). Each range opens both HTTPS and SSH. Keep the range you administer the server from in `lan_cidrs`, because moving it out closes its SSH at the next provision.

   List the office's VPN pools in the optional `https_only_cidrs` to open HTTPS alone. GIDEON refuses the file if the list covers more than 512 distinct IPv4 addresses. A mobile network's range exceeds that limit, so connect phones to the office VPN to reach the page. An address that also falls inside a `lan_cidrs` range keeps its SSH access.

   Each range in the optional `ssh_only_cidrs` gains SSH alone, and for administrators only: a login from it is by key, for an account that can `sudo`, and root is refused. The office's VPN pools go there when an administrator works from a phone, as §13 describes, and they can stand in `https_only_cidrs` as well so that the same devices reach the web page. A mobile network does not belong there, because every device on it could then reach the SSH port. The site file is refused when one of these ranges overlaps a `lan_cidrs` range, which already has SSH by key for every account but root, or when the list covers more than 512 addresses in all.

   [docs/runbooks/office-services-setup.md §6](office-services-setup.md) describes how to use the optional `https_address` key for staff phones whose home-screen Web Clips need to reach GIDEON over the device VPN.

   Set `docker_address_pool` when an office host sits in a range Docker could assign to a container network. The next provision writes the pool and restarts Docker once, so announce a window for every container on the box. A network made before the restart keeps its subnet until it is removed. Pause anything that makes networks, such as a CI runner, from just before that provision until it finishes. Preflight's `docker-networks` row refuses while any Docker network's subnet covers a host the site file names or a range in any of the three lists, and names the network and its Compose project.
4. **Provision again**. The site-dependent steps, `egress-proxy`, `firewall`, `time-sync`, and `timezone`, are blocked until the site file exists, so this second run is required. Preflight refuses on any unconverged step.

   ```bash
   gideon host provision
   ```
5. **Preflight**. The command re-checks every provisioning step, then runs the install-time checks: the directory, the relay, the backup target, TLS material, ports, and disk. It exits 0 if and only if nothing refuses. Install opens with the same preflight, so a refusal here is a refusal there.

   ```bash
   sudo ./preflight.sh
   ```
6. **Install**. The command runs nine phases. Each nested command prints its own rows first, then install prints one phase row after it:

   ```bash
   sudo ./install.sh
   ```

   | Phase | Runs | What it proves |
   |---|---|---|
   | `preflight` | The command runs the preflight above. | The office services are reachable and correct before anything is built. |
   | `apply` | `apply` runs fourteen stages. | The stack is up and verified. The first run prints each break-glass password **once**. Break-glass passwords provide local administrator sign-in when the office directory does not work. Apply fetches the profile's models and the unserved ones into `/data/models` (about 55 GB, the time set by the office's bandwidth). Later runs verify them in about a minute. The engine lock is the box's exclusive claim on the engine. If an evaluation holds it, apply refuses naming its holder. Wait for it to finish, then re-run install. Its earlier steps are safe to repeat. |
   | `reconcile` | `users reconcile --now` runs. | Directory membership determines the frontend's roles, and audit rows are written. |
   | `worker-verify` | `gideon worker verify` runs on every host, including a no-GPU host. | The worker takes a verification job from the queue and completes it. If the phase refuses, do not go live. Read `gideon logs gideon-worker`, then run `gideon worker verify` by hand. When it passes, re-run `gideon install`. |
   | `engine-verify` | `engine verify` runs. | The engine answers at length and in structured form and returns a valid query plan. The guardrail's refusal arrives inside a real chat turn. Eight Research cases then each send one question with frozen passages through Legal's answer path, and pass when the answer completes, every citation it renders is one the case lists, no raw source tag is left, and the recorded citation counts agree. These checks take eleven turns over about four to ten minutes as the eval identity, the account GIDEON's own test turns sign in as; a re-sent case adds a turn. The embedding server returns unit vectors at the lock's width and records a batch's throughput and one query's latency. The reranker scores a passage above a distractor, runs with the lock's flags, and records one pair's latency and a batch's throughput; a profile that pins no reranker skips these checks. A failure stops install at this stage. Follow the failing check's fix, which prints `gideon logs <service>` when it calls for a server's logs. A no-GPU host prints one skipped row (`v0.1.22`). If an evaluation holds the engine lock, verify refuses naming its holder. Wait for it to finish, then re-run install. Its earlier steps are safe to repeat. |
   | `backup` | `backup run` runs. | The first set exists, full on a fresh box and incremental on a re-run. |
   | `drill` | `backup drill` runs. | That set restores into the throwaway project, and the frontend comes up on it. |
   | `audit` | — | One `install` row with phase `applied` records the phase durations and the set label. |
   | `url` | — | The last line printed is `https://<hostname>/`. |

   A failed phase stops the run, and its fix names the nested command to run by hand (`Run sudo python3 -m gideon backup drill, correct its refusal, then re-run install.`). Re-running install on a live box is safe because every nested command is idempotent. A re-run is a no-op apply, a fresh incremental set, a drill, and the URL.

   An `install` row with phase `intent` is written once apply has converged the stores. A failure in preflight or apply leaves no row because the writer does not exist yet. Their own rows are the record.

   **The weights tree** (`v0.1.5`): apply's `models` stage, between `pull` and `recreate`, makes `/data/models` hold the profile's models and the lock's `unserved` ones in the Hugging Face hub-cache layout. Every file is verified against `models.lock`. Run `gideon models pull` for the same converge by hand. A re-run verifies and fetches nothing.

   The tree is derived state outside the backup set because it is derived from the model lock. After a rebuild, apply fetches it again. The pull keeps the pinned set and the newest previous complete set, so `upgrade --rollback` can re-apply the previous release without a download. Older sets are removed, and each removal is printed.

   `/data/models/gideon/pulls.yaml` is the pull's record. A pull that stops mid-file resumes on the next run. A second pull started while one runs refuses naming it.

   **The engine** (`v0.1.6`): on a GPU host, apply renders `gideon-generator` from the profile's `serve` block, using the vLLM image at its `images.lock` digest. The recorded GPU 0 card is reserved by UUID through CDI. `/data/models` is mounted read-only, and no port is published. Apply starts the engine in the `start` stage.

   The model takes minutes to load, so `verify` waits for the model servers together for up to the longest of their allowances from the start stage. This uses the same clock as each container's healthcheck. It reports `model servers healthy N s after start`, the moment the last of them answered. Every other service keeps its one-minute bound.

   The embedding server, `gideon-embed`, is the engine's sibling on the same image. It uses the recorded GPU 1 card by UUID, with a fixed share of that card held from its start. Its own key, `/etc/gideon/secrets/embed_api_key`, is read inside its container, and the same wait applies. It starts only when that share is free on the card; otherwise its logs name the shortfall, and `verify` fails naming them.

   The reranker, `gideon-rerank-2`, orders a Legal answer's passages by relevance. It is the third server on the same image and the second on the recorded GPU 1 card. Its key is `/etc/gideon/secrets/rerank_2_api_key`, read inside its container, and the same wait and the same start condition apply. It scores through a prompt template GIDEON renders to `/etc/gideon/rendered/model-servers/qwen3_reranker.jinja` and mounts read-only. A profile that pins no reranker, the trial profile among them, renders none.

   The engine's API key is the generated secret `/etc/gideon/secrets/engine_api_key`. The `secrets` stage creates it only when absent. It is read inside the container and does not appear in the Compose file, argv, or a row. Each model server requires its key on every route but `/health` and `/metrics`. GIDEON middleware enforces this, loaded by the engine from a rendered file, so a client without the key sees 401 on any other route.

   Find the `GPU KV cache size` and `Maximum concurrency` lines with `gideon logs gideon-generator --since "$(uptime -s)" --grep 'GPU KV cache size|Maximum concurrency'`. The boot time limits the read to the current boot. A vLLM image or model pin bump restarts the engine inside apply after the `models` stage. A rollback to a release without the engine removes its container as an orphan and leaves the key file. On a no-GPU host none of this is rendered.

   To rotate the key, run `gideon secrets rotate engine_api_key` (`v0.1.40`). The command first refuses when `apply` has pending changes or has not verified. Run `gideon render --diff`, then run `gideon apply`. The rotation command then prints what it will do. The engine is recreated with a cold start bounded by apply's engine wait, and the key's second mount, `gideon-api`, is recreated in seconds. The command writes a new value to the same path as `root:gideon` 0440 and force-recreates the engine once. A file secret is a bind mount, so the new key reaches only a new container. This is the rule `tls reload` follows for Caddy. The command converges the rest as apply does: verify, then record `applied.yaml`. Afterward, `render --diff` reports nothing.

   Since `v0.2.29` the frontend is not among the consumers: the engine's key left its env file at the cutover. The frontend's own connection key is `gideon_api_key`. Run `gideon secrets rotate gideon_api_key` to recreate `gideon-api` (its mount) and the frontend (its env file's owner).

   Run `gideon secrets rotate embed_api_key` to recreate the embedding server, with a cold start bounded by the same wait, then its key's other mounts, `gideon-api` and `gideon-worker`, in seconds.

   Run `gideon secrets rotate rerank_2_api_key` to recreate the reranker, with a cold start bounded by the same wait, then its key's other mount, `gideon-api`, in seconds.

   Run `gideon secrets rotate owui_extraction_key` to recreate `gideon-api` in seconds, then the frontend, which carries the hook's key in its env file. An upload sent between the two recreates fails with HTTP 401 because the frontend still holds the older key. On a no-GPU host the rotation recreates the frontend alone.

   General is the chat branch users talk to, with internet search and no case-matter access. Once General is live, rotate in an announced maintenance window if the rotation recreates the engine, because the cold start makes General unavailable. The command raises no banner of its own, so the window recorded with `gideon window set` (§2) is the banner users see. A maintenance window is an announced span when General may be unavailable; §2 sets its rules. The command does not gate on the clock.

   The same command rotates `webui_secret_key`, recreating the frontend once and ending every signed-in session. For `searxng_secret_key`, it recreates SearXNG through the recreate rule. With search off, nothing consumes that key, and the command says so and writes nothing.

   Rotating `qdrant_api_key` recreates the vector store and `gideon-worker` in seconds, then the frontend, whose store token that key signs. Until the frontend is back, a file deleted answers as it does while the store is down. A `qdrant_read_only_api_key` rotation recreates the store and `gideon-api` in seconds and leaves the frontend running. Signed-in sessions stay because the session key does not move.

   On the build box, the `gideon-ci` sibling mounts three of production's files by path: the engine key, the embedding key, and the sibling reader's password, `postgres_gideon_ro_sibling_password`. Where the hardware profile pins the reranker it mounts a fourth, the reranker key. A file secret is a bind mount, and `tools.cistack up` recreates nothing that stands, so after rotating any of these files run `sudo python3 -m tools.cistack down`, then `sudo python3 -m tools.cistack up`. The sibling reader's password is a role password, so `secrets rotate` refuses it and prints the hand procedure: alter the role first, then rewrite the file in place. No production service mounts that file, so nothing of production's is recreated. A sibling whose password file and role disagree fails `up` at `verify` with a refused sign-in.

   For `opensearch_password`, the lexical store is recreated and takes about ten seconds to become healthy. Rotating `opensearch_metrics_password` recreates the lexical store and Prometheus, and the scrape resumes within a minute. Rotating `opensearch_turn_password` recreates the lexical store and `gideon-api`.

   For `opensearch_transport_key` and `opensearch_transport_cert`, the lexical store is recreated. Rotating the certificate alone renews it from its standing key before its ten-year end date. Rotating the key re-issues the certificate with it.

   For the two minted keys, `gideon_admin_api_key` and `gideon_eval_api_key`, the apply-manifest stage removes and re-mints the file. Nothing is recreated.

   Run `gideon secrets rotate grafana_admin_password` to reset Grafana's stored password through Grafana's own CLI inside the container. It needs no old value. The command then rewrites the file and verifies the sign-in without recreating anything. Use it for a stored password nobody knows. Copy the file's new value into the office password manager.

   Every other name refuses before any change and names the office's path for that supplied secret. For `tls_key`, replace the files, then run `gideon tls reload`.

   For `ldap_bind_password` and `smtp_password`, replace the file, then run `gideon apply`. Grafana mounts those files, which the recreate rule does not see, so force-recreate Grafana by hand afterward: `sudo docker compose -f /etc/gideon/rendered/compose.yaml up -d --no-deps --force-recreate grafana`.

   For `proxy_auth`, replace the file, then run `gideon apply`.

   A Postgres role password also refuses, because the role itself holds the value; `postgres_gideon_upload_password`, the extraction hook's role, is one. So do `gideon_admin_password` and `gideon_eval_password`, because the frontend's account holds it.

   `pgbackrest_repository_passphrase` refuses because pgBackRest cannot re-key the repository. Changing the passphrase requires a new repository and a full backup, following docs/runbooks/backup-restore.md §9.

   The rotation transcript is the record. A restore of a set made before a rotation brings the older value back. After running `gideon apply` for that restore, run `gideon secrets rotate <name>` for every secret rotated since the set was made.
7. **Hand over the URL**, and test alerts once so the page path is proven through the relay (`observability.md`).

   ```bash
   gideon alerts test
   ```

Run `gideon corpus install <label>` to fetch and verify the files a committed lockfile pins. It stages and ingests each court's rows, then calls the build for each collection whose inputs changed. The build clusters near-duplicate chunks and builds both halves of an index generation, a complete build of one collection's indexes. It materializes each cited case's risk state for the generation and writes its build report to the record. The install records the label as installed and removes its work directory (the release-files runbook's §10). Installing a new generation leaves Legal's description unchanged because users can search that generation only after promotion. Run `gideon index build caselaw` for the same build directly. Run `gideon index build caselaw --sample` to build the eval sample generation on the `gideon-ci` sibling, the standing second stack on the server.

Run `gideon index promote <generation>` to serve a built generation. It runs the build gates as one recorded eval run and refuses on any failure with nothing changed. Then it marks the generation live in the record and points both stores' aliases at it. The previous generation is retired and kept seven days. Run it again after a failure between the two stores.

After both stores point to the live production `caselaw` generation, the `coverage` row updates the Legal chat's description in the model picker so users see which courts Legal searches and how current the case law is. The lockfile must belong to the live generation and match the hardware profile's corpus line. If several match, promotion uses the newest one in the checkout. If the `coverage` row fails, the generation is already live. Run `gideon apply` to write and verify the description.

Run `gideon backup run --full` after a production promote.

Run `gideon index report` to print what the record holds after an install or a build. It lists the lockfiles, the generations and their states, and the live or a named generation's documents per court. Run `gideon index report <generation>` to read a generation still building. A collection's build, by either command, starts only with a passing smoke run of its lockfile on the sibling's sample.

**No-GPU host.** `sudo python3 -m gideon host provision --no-gpu` writes `/etc/gideon/no-gpu` once. It is refused on a host with an NVIDIA device. Every later command reads the marker, so the driver and toolkit steps are skipped, and the DCGM exporter, its scrape job, the GPU board, and the driver-drift rule are not rendered. `--only` on a skipped step refuses and names the marker.

To leave the mode, remove the marker, then re-run provision. The next apply renders the removed files as new. The marker is not carried in a backup set.

**GPU record.** The first render on a GPU host, including `render --diff`, writes `/etc/gideon/gpus.yaml` from `nvidia-smi -L` order. Later renders bind each `models.lock` GPU position to that recorded card. If a recorded card is no longer reported, render refuses with its position and UUID.

After a card change, remove the file as root with `sudo rm /etc/gideon/gpus.yaml`, then run `gideon render --diff` to re-record the cards. Inspect what moves before applying. The record is not carried in a backup set.

**Build box.** The KVM, registry, runner, archive-tools, session-hook, read-wrapper, and development-account steps (`kvm`, `registry`, `gh-runner`, `archive-tools`, `session-hook`, `dev-wrappers`, and `dev-account`) converge only on TNMD's box. Declare it once with `gideon host provision --build-box`, which writes `/etc/gideon/build-box`. Every other host skips those steps. A no-GPU host cannot be declared the build box, nor the build box a no-GPU host. The marker is not carried in a backup set.

When a host already runs the three units as it crosses `v0.1.68`, run `gideon upgrade <tag>`. Its provision skips the three with a reason naming the declaration, leaving their units running. Its apply renders the host-unit rule and the runner's unit pattern away. Then run `gideon host provision --build-box`, which reports the three `ok`, followed by `gideon apply`, which renders the rule and the pattern back. Keep the transcript as §2 says. TNMD's box was declared on 2026-09-16, at `v0.1.71`'s release, before any upgrade. Its crossing was recorded with the marker removed to leave the mode, then the three commands.

To leave the mode, remove the marker, run provision again, then apply. The three units stay until removed by hand. Until then, `restore` refuses on a host whose registry is still active.

## 6. The acceptance run

This section records the maintaining office's proof of the receiving-office sequence on a throwaway VM. The harness runs on the build box at a minor release; a receiving office does not run it.

An agent session on the build box may run the harness, since the VM holds no user data. A restore or rollback of the box's own real user data stays a computer systems administrator's step outside the session (§3).

The acceptance harness builds a throwaway VM from the pinned image and converts it to the LVM layout used on the box, proving the receiving-office sequence in a clean environment. The VM has its own office services and reaches the real directory over NAT, while the harness runs a STARTTLS + AUTH SMTP sink on the libvirt bridge. The VM is its own backup target, and a throwaway CA is bundled with the office root. With `--synthetic-site` the default form's VM instead reaches an LDAPS directory the harness runs on the libvirt bridge beside the sink, holding made-up groups and users and a bind password made for the run, and its CA bundle is the throwaway CA alone, so the VM holds no office value, certificate, or secret. The stand-in answers no time requests, so the VM keeps time from chrony's other sources, and a warning from preflight's `ntp` row would not stop the run. The sequence is exactly the one in §1 above. Every product command runs as `sudo … 2>&1 | tee`, with its transcript retained under `--out`.

The harness prints one row per stage on its own stdout, and that output, under `sudo … 2>&1 | tee`, is the run's first record. A transcript file under `--out` exists for every product command run inside the VM, with a name that uses the stage's two-digit position in the table:

| Stage | Product command in the VM | Transcript under `--out` |
|---|---|---|
| `provision` (7) | `host provision --no-gpu` | `07-provision.txt` (`-2`, `-3` after a `reboot-required` row) |
| `provision-2` (10) | `host provision --no-gpu` after the site file | `10-provision.txt` |
| `preflight` (12) | `./preflight.sh` | `12-preflight.txt` |
| `install` (13) | `./install.sh` | `13-install.txt` |
| `alerts` (14) | `alerts test` | `14-alerts.txt` |
| `rehearse` (16) | `./upgrade.sh <rc tag>`, `--rollback`, again, again. The tag is signed by the run-local key trusted by the mirror's trust commit | `16-rehearse-1-upgrade.txt` … `16-rehearse-4-rollback.txt` |
| `restore` (17) | `backup push`, `restore --from target`, `apply` | `17-restore-1-push.txt`, `17-restore-2-restore.txt`, `17-restore-3-apply.txt` |
| `verify` (18) | `./preflight.sh` | `18-verify-preflight.txt` |

Beside them, `console.log` holds the VM's serial console, the boot transcript when SSH does not answer. The `mail/` directory holds every message the sink accepted, with its authenticated user and TLS fact. The other stages run on the box and leave only their row: preconditions, image, seed, services, boot, clone, reboot, site, authorize, probe, teardown.

`--until <stage>` stops after a named stage (`provision-2` names the second provision), while `--keep` leaves the VM defined and running and the harness prints its address. The run's SSH key and known-hosts file stay under `/var/lib/libvirt/images/gideon-acceptance/<name>/`, and the next run first tears down a same-named leftover and the sink's firewall rule. The harness runs on the build box under a CSA's or the dev seat's own sudo. The dev seat is the CSA account the maintaining office's developer uses on the box. No runner invokes the harness.

Acceptance runs happen at minor and major tags. A patch tag runs the harness only when a change it carries calls for a run, because the box's own upgrade otherwise proves it. Run against the local tag before the push, and commit its rows and transcripts as the tag's evidence, the record; the same run from the box's checkout re-makes the record at any later tree. A tag can name any commit its pusher can reach, so trust rests with the two CSAs authorized to create a `v*` tag, rather than anything in the tag's tree. A `v*` ruleset restricts who can create tags an office clones. The release's two-CSA run proves the install sequence in a clean VM and replaces the earlier by-hand exercise.

Transcripts redact print-once values and age identities before they reach the host, and an evidence check scans them for a complete age secret or an unredacted print-once line. On TNMD's box a complete run takes under six minutes (the plan estimated 45), including image conversion, boot, two provisions, preflight, install with the drill, `alerts test`, the four rehearsal legs, the push and target restore, and verify. The converted image boots in about nine seconds. The candidate tree's passing run is `08-acceptance-run-2026-09-03/`.

**What the runs of this release found.** Each issue was fixed in the same release. The firewall step's `DOCKER-USER` drops judged every forwarded packet to ports 443 and 5000, including the VM's NAT egress, so no HTTPS download from the VM could succeed. The drops were changed to name the Docker bridge they forwarded into.

A fresh cloud image shipped empty apt lists, so the first `apt-get install` could not locate `skopeo` or `age`. Every install was changed to update first.

Python 3.13+ verified TLS chains strictly, so the throwaway CA was given a key-usage extension, and each leaf its usages and server-auth purpose.

Apply's registry and pull stages judged every `images.lock` pin, while Compose pulled only the rendered services. The DCGM exporter failed digest verification because it was not rendered on a no-GPU host, so apply was changed to judge the rendered stack's images.

The restore's `verify` stage refused an empty root because `sha256sum -c` refused an empty list. `/data/registry` held nothing on a no-GPU host, so a root with no files was then verified without the call.

After the rehearsal's two promotions, a `restore --from target` refused because pgBackRest's default recovery followed the cluster's current timeline, which had forked before the set's backup. Every set restore was changed to name its own backup, that backup's timeline, and its target. This was the third timeline lesson after `v0.0.27`'s two.

A failed provision row was also changed to carry the failed command's own text, which made the second of these issues visible.

**The `v0.1.0` run.** The local-tag acceptance run on TNMD's box ran from 2026-09-03T21:28:56-05:00 to 2026-09-03T21:34:41-05:00, before the push. Every stage was ok, exit 0. The VM installed to its URL, and `alerts test` delivered through the sink. The run completed the four rehearsal legs on `v0.1.1-rc.1`, the push and the target restore. Verify confirmed release 0.1.0 by the applied record and the checkout's `--version`. The run produced sixteen authenticated TLS messages and thirteen transcripts, then tore down the VM. The pushed tag's own run, below, was the record until the tag-triggered run was retired, and from then the evidence commit's rows were the standing record.

**The CI record.** The pushed tag's run refused at `boot` because its output directory was relative to the runner's workspace, while libvirt opened the console log from its own working directory. Local runs had used an absolute output path. The root run also left root-owned bytecode caches in the workspace, and the next checkout failed because the runner could not remove them. Hotfix `v0.1.1` used an absolute output path and avoided writing bytecode after the harness started. It returned the checkout's caches with the transcripts and let the acceptance workflow be dispatched again for a selected tag.

The standing rerun against `v0.1.0` passed every stage from 2026-09-04T02:51:53Z to 2026-09-04T02:57:48Z. Its transcripts were preserved as an artifact, and the workspace held nothing root-owned afterward. While the workflow stood, a red tag run caused by the harness or workflow, rather than the tag's tree, was re-made the same way: the operator dispatched the acceptance workflow at that tag.

**The `v0.2.0` run.** Both acceptance forms ran against the local tag on TNMD's box from the release worktree before the push. The no-GPU install passed every stage in 1252 seconds and completed `alerts test`, four rehearsal legs on `v0.2.1-rc.1`, the push and target restore, producing sixteen authenticated TLS messages and thirteen transcripts. The full-restore form then restored the box's newest set from release 0.1.81, passed every stage in 1196 seconds, and peaked at 155 GB in its run directory.

The box itself then upgraded 0.1.82 to 0.2.0 from the checkout on `main`, and `engine-verify` passed. The run transcripts were kept with the release records. The pushed tag's own two-step run was the standing record while the tag-triggered run stood.

**The `v0.3.0` run.** The tag was cut twice. At the first cut, the install form went red twice on the office resolvers answering `0.0.0.0` for `huggingface.co`, and an allowlist entry for the box cleared that problem. The install form also went red once at its in-VM restore, which ran inside the 01:00 backup's minutes; the restore passed on the next run started outside that hour. The full-restore form then went red at its second `apply` because the restored applied record named the build box's nightly units, which the no-GPU VM had not linked, and `apply` refused to disable them. That fix moved the tag.

At the re-cut tag, the no-GPU install passed every stage in 1137 seconds and produced eleven authenticated TLS messages and thirteen transcripts, with about 52 GB allocated. The full-restore form restored the box's newest set from release 0.2.98 and passed every stage in 1101 seconds, peaking at about 168 GB.

The box then upgraded 0.2.98 to 0.3.0 from `/opt/gideon` in about six minutes. Its apply recreated nothing, and `engine-verify` passed. The run transcripts were kept with the release records. The pushed tag's own two-step run was the standing record while the tag-triggered run stood.

## 2. Upgrading: `gideon upgrade <tag>`

An upgrade moves an installed box to a newer release after its release note has arrived, inside the quiet window described below. It takes a full backup set before moving the checkout, so rollback has a way back, then runs the new tree's own commands.

Run as root from any directory against the install home's clean work tree. The install home is `/opt/gideon`, which holds the installed release, and its work tree must have no changes to tracked files. An untracked file is no obstacle, so `gideon upgrade <tag> 2>&1 | tee <transcript file>` keeps the command output with the office's records. The command runs from the *current* release's tree and hands over to the new tree's own CLI after the checkout; nothing of the new release is loaded into the running process. `sudo ./upgrade.sh <tag>` from the checkout runs the same command.

The installed release's site loader refuses keys it does not know from every command and timer running from `/opt/gideon`, and `upgrade` loads the site file before checking out the new release, so a key the new release introduces would stop the upgrade before it starts. Add any key named in a release note's "new site keys" line to `/etc/gideon/site.yaml` only after that release's `upgrade` finishes, then run `gideon host provision` followed by `gideon apply`. `docker_address_pool` is the first key that follows this sequence.

For `backup.target.protected_path`, also wait a day or more after the upgrade until a target copy holds the marker that a push wrote, following docs/runbooks/office-services-setup.md §3. Remove that key before rolling back to a release that does not know it.

Before upgrading to the release that introduces the address limits, check `lan_cidrs`, `https_only_cidrs` and `ssh_only_cidrs` in `/etc/gideon/site.yaml` against the release note and correct any entries that fall outside the new rules. The new release refuses IPv6 ranges, noncanonical entries, repeats and `/0` in `lan_cidrs`. It also refuses more than 65,536 distinct addresses in `lan_cidrs` or more than 512 in `https_only_cidrs`. The installed release still loads such a file before checkout, though a very wide range can cause its `preflight` stage to stop on the `docker-networks` row before the backup. If the file passes preflight, the upgrade stops after checkout at the new release's `provision` stage. The refusal names the list and the entry's index. Correct the file before retrying or rolling back, because both `gideon upgrade <tag>` and `gideon upgrade --rollback` now run from the new tree and check the file under the new rules before their first stage. Once the file loads, you can start the rollback or repeat the upgrade with the same tag to resume at provision and reuse the backup set as described in §4.

**From go-live.** A tag is user-facing from the office's first users; before them, the rules below do not bind. The **quiet window** is weeknights 19:00–06:00 and Friday 19:00 to Monday 06:00 in the site's timezone (TNMD: America/Chicago). Work is window-bound when it sends requests to the engine on GPU 0. The nightly is the one scheduled task that does this. `gideon-eval-nightly.timer` fires at 22:00 office time every night, weekends included, and runs `general-smoke`, `guardrails`, the five gated `research-qa` suites, and, where the release ships its slice, `judgments` as one `--kind nightly` process. The engine-reaching suites share one engine lock claim, waiting behind another GIDEON run when needed. Every suite must start inside 19:00–06:00, and the process stops and records a partial run for any suite still running at 06:00.

Run a release's upgrade inside the quiet window. It needs no notice of its own, because the command shows an announcement while it runs and a typical upgrade restarts a few of GIDEON's own services in seconds. A restart cuts off an answer that is still being written, so tell the office once which hours GIDEON is updated in. An urgent fix for a wrong answer, exposed data, or an outage can run at any hour.

A **maintenance window** is an announced span inside the quiet window for work that keeps GIDEON down longer than an upgrade does: a reboot, a driver or Docker change, a restore, or the proof of a new model. The release that first opens GIDEON to the office takes one too. Announce it at least one working day ahead, with weekend nights as the default. Read the cost of either beforehand from `render --diff`'s recreate row, and count on the whole stack only when `provision` or a rollback needs it.

Record the start and end in office time with `gideon window set --start "<YYYY-MM-DD HH:MM>" --end "<YYYY-MM-DD HH:MM>"`, adding `--silence "<rule title>"` for each alert the work would trigger as described in `docs/runbooks/observability.md` §5. Run it again with new times to move the window. Use `gideon window withdraw` to withdraw it. The frontend banner follows the record within a minute. An upgrade, a rollback, or an apply that recreates or finds down a service a user's turn passes through announces itself whether or not a window is recorded, and its announcement replaces the under-way window's until it exits. The frontend shows the model-under-test announcement when the installed release lacks the pin the server is serving, so if an upgrade to a tag that changes a pin stops between checkout and apply, the announcement stays until the upgrade is run again or rolled back. Paste the complete output of `gideon window show --note` into the release note's Next maintenance window section so it uses the same record.

At least one working day before a maintenance window, tell the users and the supervisor when it is. Send both the release notes from `docs/release-notes/` in one weekly email, so that an update every evening does not become a message every evening. The release note's `## Breaking` section is what the `version` stage below prints. A model upgrade's proof window precedes its tag. Announce it under `docs/runbooks/model-upgrade.md` §4, then send the release's note with the tag.

A release's tag and note can be published before its maintenance window, and a single upgrade to the newest tag carries every release since the installed one, so read each release's note before upgrading.

| Stage | What happens | Fix on a refusal |
|---|---|---|
| `preconditions` | The command requires root, a valid site file, Docker Compose answering, and a checkout that is a git work tree with a clean status. It resolves the owner from the directory. | Commit or stash as the owner, then re-run. |
| `fetch` | `git fetch --tags --force origin` runs as the owner, and the tag must resolve to a commit. A tag the fetch moved is named with both commits. If the fetch fails but the tag is already present, the command continues and says so. | Fetch by hand as the owner with the same command, then re-run. |
| `signature` | `git verify-tag` runs as the owner against the installed tree's `config/release-signers`. The command refuses a lightweight, unsigned, foreign-key, or unverifiable tag before anything is checked out. | Confirm the tag on the project's tags page and release note, then re-run. For a newer signing key, upgrade first to the release whose signers file carries it. Restore a missing signers file by following `docs/runbooks/release-files.md §12`. After TNMD's notice of a compromised key, follow the procedure in `docs/runbooks/release-files.md §12` because there is no release that adds the new key alongside the compromised one. |
| `version` | The tag's tree must declare the version its name says. A lower version refuses, naming `upgrade --rollback` and `restore`, while the same version is a re-run. **A different major prints the release note's `## Breaking` section first and refuses without `--acknowledge-breaking`**. | Read the section, then re-run with the flag. |
| `preflight` | The current tree's install-time checks refuse as `./preflight.sh` does and report provision steps here. An unconverged step warns instead of refusing because the new release's `provision` stage converges it and its `preflight` judges it. | Correct the office service it names, then re-run. |
| `backup` | The pre-upgrade set, `pre-<tag>`, is a full set whose manifest must record the commit the checkout is leaving, rollback's way back. When the plain label exists from an attempt that did not cross the checkout, a suffixed `pre-<tag>-<timestamp>` set is taken because the earlier one may predate later writes. When the checkout already stands at the tag, an earlier attempt crossed it, so the newest `pre-<tag>[-…]` set naming another release is **reused** and is not re-taken. | Follow the fix in the backup's own rows. |
| `audit-intent` | One `upgrade` row records the from-version, to-tag, both commits, and the set label. | Correct the Postgres service, then re-run. |
| `announce` | The command takes the unavailability announcement's lock, and the banner list shows users that GIDEON is unavailable right now, with the window's end while a recorded window is under way. The row names the raised id, or says the announcement is not shown yet when the frontend or the window's record does not answer. It never refuses. | — |
| `checkout` | `git checkout --detach <tag>` runs as the owner and is skipped when already there. | Re-run the command. |
| `provision` | The **new tree's** `host provision` runs with `--acknowledge-disruption` passed through when given. Its rows are streamed as they happen, and it exits 0 on `blocked` and `reboot-required` rows. | A failed child names its refusal and the fix to re-run `gideon upgrade <tag>`, with `--acknowledge-disruption` when the provision row asks for it. The next stage judges `blocked` and `reboot-required`. |
| `preflight` | The new tree's preflight gates apply and runs the new release's own readiness checks. An unconverged or `reboot-required` step, or a new office-services requirement, refuses here; nothing of the product has changed yet. | **Reboot if asked. Then re-run `gideon upgrade <tag>`**. The checkout is already made and the set is reused, so the re-run resumes here. |
| `apply` | The new tree's `apply` runs fourteen stages, streamed. A pin bump in `models.lock` fetches the new revision here, before the engine restarts. | Run `gideon upgrade --rollback` unless the row names the engine lock's holder. When the row names that holder, nothing was changed. Wait for that evaluation to finish, then re-run `gideon upgrade <tag>`, which the version stage accepts as a re-run. |
| `verify` | The new tree answers `--version` with the tag's version, and the applied record names it. Every service the rendered project declares has a container that is running and healthy on a fresh read. | Run `gideon upgrade --rollback`. |
| `worker-verify` | The new tree runs `gideon worker verify` to check that the worker completes a queued job. | Read `gideon logs gideon-worker`, then run `gideon worker verify` by hand. When it passes, re-run `gideon upgrade <tag>` with the same tag. Run `gideon upgrade --rollback <tag>` with that tag only if that hand run fails again. |
| `engine-verify` | The new tree's `engine verify` runs as a passthrough child, and its failing row names its own server's logs. | Run `gideon upgrade --rollback` unless the row names the engine lock's holder, the model's decline on every attempt, or a different sub-query count in the `plan` row. When the row names that holder, nothing was changed. Wait for that evaluation to finish, then re-run `gideon upgrade <tag>`, which the version stage accepts as a re-run. When the failing row names the model's decline on every attempt (the trip's `answered`, the structured row's `length`, a `research-<id>` case exhausted after proving nothing on every attempt), or the `plan` row names a different sub-query count, nothing is broken. Run `gideon engine verify` by hand. When it declines again or the count still differs, supersede the case as `eval/engine-verify/README.md` says. Do not run `gideon upgrade --rollback` for that decline or that count. A `plan` row naming a fallback is the engine's failure, and the rollback stands. |
| `audit-applied` | The `upgrade` row records the durations. | — |
| `clear` | On every exit after `announce`, the command releases the lock and takes the banner down. The row names the cleared id, or leaves the banner to the next `announcements sync` firing when the frontend does not answer. A killed command's banner goes at that firing too. | — |

The standing next step after a failure depends on where it happened. Before the checkout, correct the problem, then re-run. At the new tree's provision or preflight, reboot or correct the problem, then re-run; alternatively, run `gideon upgrade --rollback`, which then only moves the checkout back. From `apply` onward, the usual next step is `gideon upgrade --rollback`. Follow the row's fix first if `apply` or `engine-verify` names the engine lock's holder, if `worker-verify` refuses, or if `engine-verify` reports that the model declined on every attempt or the sub-query count differs in the `plan` row.

An upgrade takes about the time of a preflight before and after the checkout (two relay test messages), one full set, a provision check pass, and an apply. The `worker-verify` stage gives the job about a minute to finish. The polling limit starts after the command queues the job. The whole stage can take longer because the command checks the time between polls. A full set takes about 35 s on TNMD's box, and the `engine-verify` gate adds about four to ten minutes. A re-sent sample adds a turn. The pre-upgrade set is not pushed; the nightly unit pushes.

The first upgrade to a release with encrypted database backups makes a new repository. Its `apply` reports `repository cipher aes-256-cbc; repository holds no backup; a full backup is due`. Run `gideon backup run --full` as soon as the upgrade succeeds, because the pre-upgrade set is the newest restore point until that full finishes. See docs/runbooks/backup-restore.md §9 for the older sets' retention and restore.

## 3. Rolling back: `gideon upgrade --rollback [<tag>]`

A rollback returns the release and data to the point saved before an upgrade when the upgrade ended red or the new release is wrong. It restores the pre-upgrade set and applies the previous release because that set *is* the record of what to restore.

Roll back while the upgrade's own quiet window is still open, before people have used the new release. Once they are back, fix the fault in a newer release instead, because a rollback also takes the chats back to the point before the upgrade, and whatever was written since then is left only in the safety set. Roll back at that point only when the new release is damaging data or exposing it and a fix would come too late.

On the build box, a computer systems administrator runs a rollback that restores real user data outside the agent session and shares only IDs and counts with the session.

The set's manifest carries the checkout's commit, the release, and the archive boundary. Restoring the set returns both data and product state to the saved point. The small record `/data/backup-staging/rollback.json` tracks how far a rollback got and exists only while a rollback is in progress (the `plan` row below).

Before rolling back to a release that predates `docker_address_pool` or `https_address`, remove each key the target release does not know from `/etc/gideon/site.yaml`. Its site loader refuses unknown keys, so its rollback stages cannot start while such a key is present. The restore replaces the site file with the pre-upgrade set's copy, which predates the removed keys because the set includes `/etc/gideon`. If you had set `docker_address_pool`, the daemon's `default-address-pools` key remains because the previous release treats it as foreign and keeps it, so the pool still protects new Docker networks.

If `ssh_only_cidrs` in `/etc/gideon/site.yaml` covers more than 256 addresses, narrow it to 256 or fewer before rolling back across the release that raised its limit to 512 addresses. The previous release's site loader refuses a wider list, so its rollback stages cannot start. When the release you are returning to does not list `ssh_only_cidrs` in its `config/site.example.yaml`, remove the key altogether, because that release refuses it even with an empty list. The restore replaces the site file with the pre-upgrade set's copy, but rollback does not run the firewall step, so the firewall's allow rules and sshd's limits still cover every pool the wider list held. Once rollback has finished, run `gideon host provision --only firewall` and read its row. The step closes port 22 to each range the restored site file does not list before it narrows the limits. A release without the key closes the port in the same way and leaves the limits file in place, which opens nothing by itself.

A rollback to a release that predates the `units` stage below can stop after its `checkout` row. The re-run is then the older release's, and it disables none of the newer release's units. Once that rollback has finished, list the unit links whose rendered file is gone, then run `sudo systemctl disable --now <unit>` for each unit listed. Clear each of those units that `sudo systemctl --failed` lists with `sudo systemctl reset-failed <unit>`. The command lists only links into GIDEON's rendered directory, so on a shared box it never names another application's unit.

```bash
sudo find /etc/systemd/system -xtype l '(' -name '*.timer' -o -name '*.service' ')' -lname '/etc/gideon/rendered/systemd/*' '!' -lname '/etc/gideon/rendered/systemd/*/*' -printf '%p -> %l\n'
```

| Stage | What happens |
|---|---|
| `select` | Rollback selects the newest complete `pre-v…` set (with or without a timestamp suffix), or the one for `<tag>` when given. Other `pre-*` labels on the box and the `pre-rollback-*` safety sets are not candidates. The selected set's commit must exist in the checkout. When the running tree already is the set's release *and* the applied record names it, there is nothing to roll back to. Use `gideon restore --from staging --set <label>` to restore the data without changing the release. When only the tree is the set's release, a rollback stopped after its checkout. The re-run resumes from the previous tree. |
| `plan` | Whether a restore is needed is judged from `rendered/manifest.yaml`, the first thing an apply writes, before any stage touches the stores. A manifest still naming the set's release proves the new tree's apply did not complete a render. In that case, rollback only moves the checkout back and re-verifies. Any other release, or a missing or unreadable manifest, means a restore. The verdict is written to `/data/backup-staging/rollback.json` beside `push.json`, recording the rollback in progress. The record is updated when the restore is done and removed once the `rollback` row is written. A re-run resumes from that record. |
| `safety` | When a restore is needed and the whole stack is running, the *current* tree takes a full `pre-rollback-<timestamp>` set. Its files, checkout copy, and database describe the release that is running. A partial or stopped stack gets none. The row says that anything written since the upgrade began is not preserved. |
| `audit-intent` | A `rollback` row is written when Postgres answers. When Postgres does not answer, which is the reason for many rollbacks, the row is deferred. The applied row later says `intent_recorded: false`, so the deferral is explicit. |
| `announce` | As on the forward path, before anything is stopped. A broken box's frontend often does not answer, and the row then says the announcement is not shown yet; the previous tree's `apply` raises it once the frontend is ready. |
| `stop` | When a restore is needed, `compose down` stops whatever is running. The previous tree's restore finds a stopped stack and takes no pre-restore set of its own. |
| `identity` | The command reads the selected set's manifest. A set sealed to one recipient was made by a tree that knows no box identity. That tree's nightly would snapshot the identity, so `/etc/gideon/backup_age_identity` is removed and the row says so. A set sealed to two keeps the identity so this box can open its own sets. The next `upgrade` mints a fresh one in its provision phase. |
| `checkout` | The command checks out the tag pointing at the manifest's commit when one exists, or the commit otherwise. The checkout runs as the owner. |
| `wrappers` | On the build box, development sessions use root-owned commands called session wrappers. Rollback withdraws the link to their release copy and every session wrapper the running release installed. Once withdrawal succeeds, it runs the checked-out release's `session-hook` and `dev-wrappers` provision steps if they exist, so the wrappers follow the checkout. A release that predates the wrappers leaves them withdrawn, and a failed step causes another withdrawal. The stage also withdraws the session adapter's files, `/etc/codex/requirements.toml` and `/etc/opencode/opencode.jsonc` first, each only when GIDEON's marker is its first line, then the plugin and the adapter, so the fence under Codex CLI and OpenCode follows the checkout too. A failed `session-hook` step withdraws them again; a failed `dev-wrappers` step leaves them. An unmarked document is another party's and is kept, the row naming it. The row names any entries that could not be removed and gives the fix for a failed step or incomplete withdrawal, to run once rollback has finished. The product's rollback continues in each case. Other servers skip this stage. |
| `render` | When a restore is pending, the checked-out release renders its own files so the repository path and cipher match the pre-upgrade set. The row reads `render: ok — render completed`. It reads `skipped (already restored by the earlier run)` or `skipped (the new release never applied)` when no restore is pending. A refusal stops before restore. |
| `restore` | When needed, the previous tree's `restore --from staging --set <label>` runs. The set is verified whole before anything is replaced, and Postgres returns to its archive boundary. |
| `units` | When this run or an earlier attempt restored the set, rollback compares the units linked from `/etc/gideon/rendered/systemd/` with the restored `applied.yaml`. It disables units the record omits, timers first, and checks that their links are gone. It then clears each one's failed state, so `systemctl --failed` does not list a timer whose file the restore removed; a unit whose state cannot be cleared is named in the row. When no restore was needed, this stage is skipped. If it refuses, the fix gives the commands to finish the cleanup by hand. |
| `apply` | The previous tree's `apply` runs. Restore leaves the frontend and ingress down and names apply as the next command. The rollback command runs it here. |
| `verify` | Verification follows the forward path against the set's release. |
| `worker-verify` | The previous tree runs `gideon worker verify`. If it refuses, do not go live. Follow the fix on the failed row above, then run `gideon worker verify` by hand. When it passes, re-run `gideon upgrade --rollback <tag>` if you gave a tag, or `gideon upgrade --rollback` if you gave none. Keep the original tag to resume the same set without repeating the restore. A bare run selects the newest set and stops at `plan` if the recorded rollback used an older one. |
| `engine-verify` | The previous tree's `engine verify` runs. If it refuses, follow the fix on the failing row, which the previous release prints in its own form, then run `gideon engine verify` by hand. Do not go live. When the failing row names the model's decline on every attempt (the trip's `answered`, the structured row's `length`, a `research-<id>` case exhausted after proving nothing on every attempt), or the `plan` row names a different sub-query count, nothing is broken. Run `gideon engine verify` by hand. When it declines again or the count still differs, supersede the case as `eval/engine-verify/README.md` says. |
| `audit-applied` | The `rollback` row is written. |
| `clear` | As on the forward path, on every exit after `announce`. |

If the rollback is interrupted after checkout and before restore, follow the render and rollback sequence in docs/runbooks/backup-restore.md §6, carrying the tag when one was given. The previous release may have no render stage of its own.

**What a rollback leaves to do.** A rollback that restored a set, whether in this run or in an earlier attempt, leaves the steps that follow any restore, except for `apply`, which the rollback runs itself. Run them only once the rollback has finished with exit 0. If it refuses after its `restore` row, keep the list it printed, follow the refusal's fix, and finish the rollback first, because the stack may not be running yet and a re-run that skips the finished restore does not print the list again.

Run `gideon host provision` first, with the mode flags of the first provision, when the restore named it, which it does when the set records no GIDEON user IDs. Then run each `gideon index build` and `gideon index promote` that the restore named, which it does when it left a search index to be built again. Finish with `gideon backup run --full`, because the incremental backups and their retention continue from a full one taken after the restore. On a terminal the closing panel lists these commands, and in the plain output they are the restore's `Next:` lines, where `apply` also appears. A rollback that only moved the checkout back restored nothing and leaves none of these steps.

**What is preserved and what is not.** The database, `/etc/gideon`, the registry, and the frontend's bulk data return to the pre-upgrade set's state. Anything written after the set was taken lives only in the `pre-rollback-*` safety set, when one could be taken. This includes a user's chat during a failed upgrade. **Host state converged for the newer release stays converged** because rollback restores the product from its set, not the host's drivers or packages. The office decides on a driver or package rollback through `host provision`; rollback does not do it.

A rollback by `upgrade --rollback` or `restore` to a tag before GIDEON's firewall rules moved into their own chain restores the older firewall writer. That writer declares and flushes the shared `DOCKER-USER` chain, so its first ufw reload erases a co-tenant application's rules there. A co-tenant is another application the office runs on the same box. Every later provision run on that older tree erases those rules again until GIDEON upgrades back. GIDEON's own published ports stay protected by the older rules. Announce the firewall consequence and the hour with the rollback. Tell the co-tenant to re-add its rules after the old tree has run. Announce the return the same way.

A rollback by `upgrade --rollback` or `restore` to a tag from before the engine's integration network, `gideon_integration`, renders `gideon-generator` on `gideon_gideon` alone. The integration network connects the engine and its clients. The older sibling tool puts its relay back on `gideon_gideon` at its next `up`. `gideon_integration` stays in place with no engine on it, so a co-tenant's client on that network cannot reach the engine until GIDEON upgrades back or the client's operator moves it back to `gideon_gideon`. Announce that consequence and the hour with the rollback. Announce the return the same way.

Release `v0.3.50` added candidate recording to `models pull`. A rollback by `upgrade --rollback` or `restore` to an earlier tag refuses at the older tree's `models` stage while the build box's pull record holds a `candidates:` map, because the older parser accepts the four slots alone and names them in its refusal. That record is `/data/models/gideon/pulls.yaml`. Only the build box meets this, since a shipped lock carries no candidate. Delete the `candidates:` map from the record by hand, leaving the four slots as they stand, then re-run the rollback, which resumes where it stopped (the `select` and `plan` rows above). Alternatively, re-run the `apply` a by-hand `restore` printed. The refusal also offers removing the whole record. Do not remove it, since a removed record forgets which sets are complete. The older tree's next pull keeps every tree it finds, including the previous set's. The older tree leaves the candidate's folder alone as one it does not know. The next `models pull <candidate>` on a tree at or above that release records the folder again and fetches nothing.

## 4. Re-runs and refusals

This section collects safe re-runs and fixes for common refusals after a command refuses or the site file changes. Every command from provision on can be run again, so the same command can follow a refusal once its fix is made.

- Running `install` again on a live box produces a no-op apply, an incremental set, a drill, and the URL. It is safe at any time.
- After editing `/etc/gideon/site.yaml`, follow the instructions for the setting in [docs/runbooks/settings.md §1](settings.md) for policies or [docs/runbooks/settings.md §2](settings.md) for office facts. Run any listed provision steps first, then run `gideon apply`. For example, a network list change needs `gideon host provision --only firewall` before apply. To see which services apply will recreate, run `gideon render --diff` beforehand. If the edit changed `alerts.*`, follow apply with `gideon alerts test` (`observability.md` §4). Place a renewed certificate in the certificate and key files, then pick it up with `gideon tls reload`. This is not a site-file edit (`office-services-setup.md` §4).
- If `apply` fails on a model server that did not become healthy and its log (`gideon logs <service>`) says the card's free memory is less than the server's desired share, another process holds that card's memory. `apply` runs no preflight of its own, so run `gideon preflight` and read its `gpu-memory` row, which names the card, the processes holding it, and each server's budget.
- Running `upgrade <tag>` again after a reboot reuses the set because the checkout is already at the tag. The run resumes at the new tree's provision.
- If provision refuses because running containers lack GIDEON's ownership mark, announce a maintenance window to every project sharing the daemon (§9). The ownership mark identifies host state as GIDEON's. Then re-run `gideon host provision --acknowledge-disruption` or `gideon upgrade <tag> --acknowledge-disruption`. When the release running the upgrade has no such flag on `upgrade`, the checkout is already at the tag. From `/opt/gideon`, run `gideon host provision --acknowledge-disruption` by hand. Then re-run `gideon upgrade <tag>`, which resumes at the new tree's provision and reuses the set.
- Running `upgrade <tag>` again after an attempt that stopped before the checkout takes a fresh suffixed set. The stale plain-label set is left alone and can be pruned by hand.
- Running `upgrade <tag>` at the tag with no earlier set naming another release means the record is gone. Go back by hand with `restore --from staging --set <label>` of an earlier set.
- `upgrade <current version>` is a re-run. `upgrade <lower>` refuses, naming `upgrade --rollback` and `restore`.
- A tag whose tree declares another version is refused. Retag it.
- A dirty checkout refuses before anything else. Commit or stash as the owner. A root-owned checkout runs git without `sudo -u`.
- `--rollback` with no `pre-v*` set refuses, naming `restore`.
- Running `--rollback` again after a failure resumes the same command from `/data/backup-staging/rollback.json`. After an interruption between checkout and restore, render first as described in docs/runbooks/backup-restore.md §6. The restore repeats when it did not finish and is skipped when it did. Apply and verify follow. With no record and the running tree and applied record both at the set's release, there is nothing to roll back to, so the command refuses. A record naming another set refuses until that rollback is finished (`--rollback <its tag>`) or the file is removed by hand after checking.
- `restore --set` with `--at` or `--from target` refuses. Use `--at` for a point in time and `--from target` for the off-box copy. A `.partial` or unknown label refuses in `select`, listing the complete labels.
- Running `gideon secrets rotate <name>` again makes a second rotation: a fresh value, with the consumers recreated again. A rotation that failed after its value was written is finished by `gideon apply`. Apply converges the carriers: the env file's owner, a minted key's re-mint, and the record. It clears the command's pending-change precondition. Where a mounting consumer (the engine) was not reached, run `gideon secrets rotate <name>` once more after `gideon apply`. A pending `apply` refuses the command until `apply` has run. This includes a site edit, a new checkout, or no verified apply on record.

### When `roots-wall` fails

A failed `roots-wall` row at provision or preflight means the mode bits grant other accounts access outside the permitted list, or root could not finish the check. The row gives the nearest managed directory and counts of directories and files. It leaves out names it found and changes nothing.

As the CSA, run `sudo find <directory> -perm /o=rwx` on the server for each named directory. Keep the results there. Compare them with the permitted entries in `gideon/host/steps/rootswall.py`. Leave other projects' trees alone. Remove unneeded entries or clear the excess permissions on the affected entries alone. Restore root's access where inspection failed.

An acceptance run's directory is closed to other accounts, so an open directory under `/data/acceptance` is one an older release left. Remove it once no acceptance run is using it. For a restore, follow [docs/runbooks/backup-restore.md §4](backup-restore.md#4-restoring). Recheck with `gideon host provision --only roots-wall` and repeat the command that stopped.

If the upgrade stopped at `provision`, the old stack still runs, the checkout is at the new tag, and earlier steps may have changed the host. Correct the row and re-run `gideon upgrade <tag>`, or run `gideon upgrade --rollback` to move the checkout back. Rolling back the checkout leaves earlier host changes in place.

## 5. The record: TNMD's box, 2026-09-03

This section records the install and upgrade on TNMD's box and holds no step to follow, so a later install or upgrade can be compared against it.

`v0.0.25` reached the box through `sudo ./install.sh`, rather than `upgrade`, because the release before it had no upgrade command and the checkout already stood at the tag. The first attempt refused at its opening preflight because the release had added the `wait-online` step and provision had not run yet, and the refusal showed that the order §1 gives is enforced. After `host provision --only wait-online`, the eight phases ran: a no-op apply, an incremental set, a passing drill, and the URL. The records were `08-install-rerun.txt` and `08-wait-online.txt`.

The rehearsal ran on throwaway tags, which were not pushed, and found two defects, each fixed by a hotfix the same afternoon:

| Leg | Command | What it proved |
|---|---|---|
| 0 | `upgrade v0.0.26-rc.1` on `v0.0.25` | The run stalled at the backup stage's readiness probe: a nested `sudo -u` under `sudo-rs`'s `use_pty` and a `compose exec` reading the terminal. It was aborted cleanly, with nothing changed (`08-rehearsal-0-stalled-on-v0.0.25.txt`). Hotfix `v0.0.26` fixed it. |
| A | `upgrade v0.0.27-rc.1` on `v0.0.26` | The run took the full set `pre-v0.0.27-rc.1`, checked out the rc tree as the owner, and completed that tree's provision 20/20, preflight, apply, and verify (`08-rehearsal-1-upgrade.txt`). |
| A2 | the same again | The run reused the set with the checkout already at the tag and completed a clean re-run (same file). |
| B | `--rollback` | The run needed a restore, took the safety set, stopped the stack, checked out the `v0.0.26` tag, and ran the previous tree's restore to the boundary, followed by apply, verify, and the row (`08-rehearsal-2-rollback.txt`). |
| C | `upgrade v0.0.27-rc.1` again | The run took the suffixed set `pre-v0.0.27-rc.1-<ts>` (`08-rehearsal-3-upgrade-again.txt`). |
| D | `--rollback` again | pgBackRest refused the Postgres restore: its auto-selection skipped the set's own backup for one on the pre-rollback timeline. The restore was finished by hand with `--set` (`08-rehearsal-4-rollback.txt`, `-4a-`, `-4b-`). Hotfix `v0.0.27` fixed it. |
| E | `upgrade v0.0.28-rc.1` on `v0.0.27` | The run completed the same sequence as A (`08-rehearsal-5-upgrade.txt`). |
| F | `--rollback` | The run was first refused by leg D's stale in-progress record, as designed. Then a rollback across two earlier promotions restored the set's own backup, followed by apply, verify, and the row (`08-rehearsal-6-rollback.txt`). |

Each rollback's unavailability, from its `stop` row to apply's `verify`, was about three minutes on this box. The rehearsal left six labelled sets under `/data/backup-staging/sets/`, pushed and pruned like any set.

The `wait-online` step converged in one row, and the box was rebooted after the rehearsal. The unit's result and the post-boot provision pass were the tail of `08-wait-online.txt`. The first real upgrade was `sudo ./upgrade.sh v0.1.1` on 2026-09-03 at 22:56 CDT (`08-upgrade-v0.1.1.txt`). It ran from the checkout on `main`, which already declared 0.1.1 because development had moved it past the applied `0.0.27`. The `version` row read it as a re-run of 0.1.1, and the fresh pre-upgrade set `pre-v0.1.1` was taken from that tree. The way back was therefore `restore --from staging --set pre-v0.1.1` rather than `--rollback`, which would have found nothing to do. The 0.0.27 tree could not have run it because its firewall check saw the DOCKER-USER block `v0.1.0` rewrote as drift, and its preflight would have refused.

Every row was ok: `fetch` reached GitHub as `fpdadmin`, and the new tree's provision moved nothing (20/20, the `kvm`, `firewall`, and `gh-runner` state already converged from the candidate tree). Apply recreated the services whose files changed, and verify confirmed 0.1.1 by `--version`, the applied record, and every service healthy. The box ran `v0.1.1`, and the checkout was back on `main`, whose product code equalled the tag.

## 7. Moving a populated image store

This procedure moves Docker's populated image store onto its volume by hand in an announced maintenance window, when `host provision` reports `docker-engine: failed` naming a populated package-default containerd root, or `apply` refuses naming that root beside an empty root on the Docker volume. The image store is containerd's directory for Docker's images; starting the daemon on that empty root would make its existing images and container snapshots disappear, so GIDEON refuses until the store is moved. Every Compose project using the Docker daemon is down during the copy, including any other project sharing it. Tell users before starting.

The survey runs with the projects up to record the lists that will be compared after the move. The copy and its checks run with every daemon stopped so nothing changes under them, and provision points containerd at the new root only after the copy is verified. The old root stays until acceptance so the move can be rolled back until then.

### Survey

Keep GIDEON and any other Compose projects running for the survey. Check free space on the root filesystem and the Docker volume, measure the current store, and record the image and container lists for comparison after the move. The move record directory is root-owned and is kept until acceptance:

```sh
sudo install -d -m 0700 /var/lib/gideon-store-move
sudo df -h / /var/lib/docker
sudo du -sb /var/lib/containerd
sudo bash -o pipefail -c 'docker image ls --digests --format "{{.Repository}}\t{{.Tag}}\t{{.Digest}}\t{{.ID}}" | sort > /var/lib/gideon-store-move/images.before'
sudo bash -o pipefail -c 'docker ps -a --format "{{.Names}}\t{{.Image}}\t{{.State}}\t{{.Label \"com.docker.compose.project\"}}" | sort > /var/lib/gideon-store-move/containers.before'
sudo docker system df
sudo cp -p /etc/containerd/config.toml /var/lib/gideon-store-move/config.toml.shipped
```

Check for pending package actions affecting Docker or containerd with `sudo apt-get update -q` and `sudo apt-get -s install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin`. If the simulation lists an action, apply it while all projects remain up with `sudo apt-get install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin`, then repeat the survey and replace the saved lists and configuration. Do not stop the daemons until the simulation reports no pending action, so a package action does not start a daemon on the old root during the move.

On a box with a self-hosted GitHub Actions runner, a running job may hold its own Compose stack on the daemon, and a package action restarts the daemon under it as Stop does, failing the job. Before applying a package action, and again before Stop, run `gh run list --status in_progress` from a clone of each repository the runner serves and wait until it lists no run.

### Stop

Stop the release registry, Docker's socket and service, then containerd. Since `gideon-registry.service` is provisioned on the build box alone, leave out every command below that names it on any other box, here and in the stages after.

```sh
sudo systemctl stop gideon-registry.service
sudo systemctl stop docker.socket docker.service
sudo systemctl stop containerd.service
sudo systemctl is-active gideon-registry.service
sudo systemctl is-active docker.socket
sudo systemctl is-active docker.service
sudo systemctl is-active containerd.service
pgrep -a containerd-shim
sudo findmnt -R /var/lib/containerd
sudo ls -A /var/lib/containerd/tmpmounts
```

Each `systemctl is-active` command should print `inactive`, with the non-zero status expected for an inactive unit. `pgrep` should print no processes and return status 1; any other failure means its result is unknown. `findmnt` should show no mounts under the old root, and `ls` should print nothing for the empty `tmpmounts` directory. If a process, mount, or temporary entry remains, leave the store in place and resolve it before continuing.

### Copy

Copy the old root to the Docker volume with the command below, which preserves hard links, ACLs, extended attributes, sparse files, and numeric owners. If interrupted, run the same command again to resume the copy:

```sh
sudo mkdir -p /var/lib/docker/containerd
sudo rsync -aHAXxS --numeric-ids /var/lib/containerd/ /var/lib/docker/containerd/
```

### Verify

With all daemons still stopped, run a second dry pass, which must exit successfully and print no itemized differences:

```sh
sudo rsync -aHAXxS --numeric-ids -n -i /var/lib/containerd/ /var/lib/docker/containerd/
```

Compare the roots' inode counts and apparent byte counts, along with the counts of character-device whiteouts under `io.containerd.snapshotter.v1.overlayfs/snapshots` and directories carrying the `trusted.overlay.opaque` extended attribute:

```sh
sudo bash -o pipefail -c 'find /var/lib/containerd | wc -l'
sudo bash -o pipefail -c 'find /var/lib/docker/containerd | wc -l'
sudo du -sb /var/lib/containerd /var/lib/docker/containerd
sudo bash -o pipefail -c 'find /var/lib/containerd/io.containerd.snapshotter.v1.overlayfs/snapshots -type c | wc -l'
sudo bash -o pipefail -c 'find /var/lib/docker/containerd/io.containerd.snapshotter.v1.overlayfs/snapshots -type c | wc -l'
sudo python3 -c '
import os, sys
for root in sys.argv[1:]:
    count = 0
    for base, dirs, _ in os.walk(root):
        for name in dirs:
            try:
                os.getxattr(os.path.join(base, name), "trusted.overlay.opaque")
                count += 1
            except OSError:
                pass
    print(root, count)
' /var/lib/containerd/io.containerd.snapshotter.v1.overlayfs/snapshots /var/lib/docker/containerd/io.containerd.snapshotter.v1.overlayfs/snapshots
```

All four counts must match. Whiteouts are device nodes and opaque markers are extended attributes, so a plain file copy would lose overlay state. Do not provision if the dry pass reports a difference or any count differs.

### Provision

A package action during provision must not start a daemon on the old root, so hold every package maintainer script back with a temporary `policy-rc.d` for the one step. If `/usr/sbin/policy-rc.d` already exists, it is the host's own policy; stop and resolve it rather than overwrite it. From `/opt/gideon`, write the new containerd root and restart the managed daemons:

```sh
cd /opt/gideon
printf '#!/bin/sh\nexit 101\n' | sudo tee /usr/sbin/policy-rc.d >/dev/null
sudo chmod 755 /usr/sbin/policy-rc.d
gideon host provision --only docker-engine --acknowledge-disruption
sudo rm /usr/sbin/policy-rc.d
sudo systemctl start gideon-registry.service
sudo containerd config dump
```

Remove `/usr/sbin/policy-rc.d` whether or not provision succeeds. The daemons are stopped, so provision cannot list the running containers it would otherwise guard; the flag acknowledges the window already announced. `--only` runs only when every step before `docker-engine` has converged. If the box's first provision met the refusal before its site file existed, write the site file and run `gideon host provision` once more before the survey. That provision run converges the rest and refuses at `docker-engine` again.

Confirm Docker's socket and service, containerd, and on the build box the registry are active, then confirm `containerd config dump` reports `/var/lib/docker/containerd` as the root. If provision or that check fails, keep both roots and use the rollback below.

### Check and accept

Wait for the containers that were running in the survey to return and for their health checks to pass, then save fresh lists and compare them with the survey. Both diffs must exit zero:

```sh
sudo bash -o pipefail -c 'docker image ls --digests --format "{{.Repository}}\t{{.Tag}}\t{{.Digest}}\t{{.ID}}" | sort > /var/lib/gideon-store-move/images.after'
sudo bash -o pipefail -c 'docker ps -a --format "{{.Names}}\t{{.Image}}\t{{.State}}\t{{.Label \"com.docker.compose.project\"}}" | sort > /var/lib/gideon-store-move/containers.after'
sudo diff -u /var/lib/gideon-store-move/images.before /var/lib/gideon-store-move/images.after
sudo diff -u /var/lib/gideon-store-move/containers.before /var/lib/gideon-store-move/containers.after
sudo docker ps --filter health=unhealthy
sudo du -sb /var/lib/docker/containerd
sudo df -h / /var/lib/docker
```

Do not accept the move until both list comparisons are identical, no unhealthy container is reported, and the engine is healthy. Every surveyed project must also have returned to its surveyed state before you accept the move. Record the responsible operator's confirmation with the move record:

```sh
printf '%s\n' '<operator confirmation>' | sudo tee /var/lib/gideon-store-move/accept.txt >/dev/null
```

### Remove

Only after acceptance, confirm once more that `containerd config dump` names `/var/lib/docker/containerd` and that the surveyed projects are healthy, then remove the old root and the temporary move record:

```sh
sudo rm -rf /var/lib/containerd /var/lib/gideon-store-move
gideon host provision
```

The closing provision, from `/opt/gideon`, should report every step converged.

### Roll back before acceptance

Rollback is available after the stop and before acceptance. Stop the registry, Docker socket and service, and containerd, then restore the saved configuration and start the old root:

```sh
sudo systemctl stop gideon-registry.service
sudo systemctl stop docker.socket docker.service
sudo systemctl stop containerd.service
sudo cp -p /var/lib/gideon-store-move/config.toml.shipped /etc/containerd/config.toml
sudo systemctl start containerd.service
sudo containerd config dump
```

Continue only when `containerd config dump` reports `/var/lib/containerd` as the root; otherwise stop and remove nothing. Then start the rest:

```sh
sudo systemctl start docker.socket docker.service
sudo systemctl start gideon-registry.service
```

Wait for the surveyed projects to return, then save fresh image and container lists and compare them with the saved lists in `/var/lib/gideon-store-move`. Confirm the old root is active before removing the copied `/var/lib/docker/containerd` root, keeping both roots until those checks pass.

## 8. Moving an occupied `/data` onto the data volume

This procedure moves existing `/data` contents onto the data volume when `host provision` reports `disk-layout: failed` and names entries held by an unmounted `/data`.

The directory is on the root filesystem and may hold another application's data written before GIDEON provisioned its volume. Mounting the volume would hide that data, so announce the move to the owning operator and use a maintenance window. The owning application stays down from **Stop** until **Start and accept**. The directory is set aside by a rename so provision can create and mount the volume in its place, and the volume is inventoried before the first copy so nothing already on it is overwritten. The set-aside tree is removed only after the owning operator accepts the move.

Keep a root-owned record in `/var/lib/gideon-data-move` until acceptance. Each completed stage writes a stamp there, and `copy.started` is written *before* copying. On an interrupted run, inspect the stamps and continue at the unfinished stage. Do not repeat the volume inventory after `copy.started` exists, because it would count the move's own copies as preexisting data. Stop if a command fails or a required tool is unavailable, and repair that condition before continuing.

### Survey

Confirm `/data` is a directory and not a mount point, and start a new record only when `/var/lib/gideon-data-move` is absent. If a survey was interrupted before its stamp, inspect the record and repeat the survey only while the original `/data` is still in place, skipping the new-record absence check on that repeat. Record the sorted top-level names as NUL-delimited data and each entry's owner, group, mode, and apparent size. Check root filesystem free space and the data's apparent size, and check that `lsof` and `rsync` are available before the stop:

```sh
sudo test -d /data
sudo findmnt --mountpoint /data             # expect no mount and status 1
sudo test ! -e /var/lib/gideon-data-move
sudo test ! -L /var/lib/gideon-data-move
sudo install -d -m 0700 /var/lib/gideon-data-move
sudo bash -o pipefail -c 'find /data -mindepth 1 -maxdepth 1 -printf "%f\0" | sort -z > /var/lib/gideon-data-move/entries.nul'
sudo bash -c 'find /data -mindepth 1 -maxdepth 1 -printf "%f\t%u:%g\t%m\t%s\0" > /var/lib/gideon-data-move/entries.details.nul'
set -o pipefail
sudo cat /var/lib/gideon-data-move/entries.details.nul | tr '\0' '\n'
sudo df -h /
sudo du -sh /data
command -v lsof
command -v rsync
```

The NUL-delimited record keeps names containing spaces or newlines intact. The following check must succeed and print nothing, because GIDEON owns these top-level names and will re-own them, while a co-tenant keeps its data outside them. If one of those top-level names is present, stop and have the owning operator rename that entry on their side, then repeat the survey before stamping it:

```sh
sudo test -s /var/lib/gideon-data-move/entries.nul
sudo bash -euo pipefail -c '
while IFS= read -r -d "" name; do
    case "$name" in
        fast|bulk|work|models|registry|drill|ci|backup-staging|acceptance|observability)
            printf "managed /data name: %s\n" "$name" >&2
            exit 1 ;;
    esac
done < /var/lib/gideon-data-move/entries.nul'
```

Use Docker's listing to record running containers with a bind mount sourced from `/data` or a path below it. With `pipefail` enabled, a failed Docker listing or inspection stops the survey; the record may be empty:

```sh
set -o pipefail
sudo docker ps -q --no-trunc |
    xargs -r sudo docker inspect --format '{{range .Mounts}}{{printf "%s\t%s\n" $.Name .Source}}{{end}}' |
    awk -F '\t' '$2 == "/data" || index($2, "/data/") == 1' |
    sudo tee /var/lib/gideon-data-move/containers.before
sudo touch /var/lib/gideon-data-move/survey.done
```

### Stop

The owning operator stops their application by its own commands. Confirm no process holds a path under `/data` open, no running container mounts it, and no nested mount remains. `lsof` should print nothing and return status 1; output, a diagnostic, or any other status stops the move. The Docker and mount listings must succeed and be empty. Do not set the stamp until all checks have passed:

```sh
sudo lsof +D /data                         # expect no output and status 1
set -o pipefail
sudo findmnt -rn -o TARGET |
    awk '$0 == "/data" || index($0, "/data/") == 1' |
    sudo tee /var/lib/gideon-data-move/mounts.after-stop
sudo test ! -s /var/lib/gideon-data-move/mounts.after-stop
sudo docker ps -q --no-trunc |
    xargs -r sudo docker inspect --format '{{range .Mounts}}{{printf "%s\t%s\n" $.Name .Source}}{{end}}' |
    awk -F '\t' '$2 == "/data" || index($2, "/data/") == 1' |
    sudo tee /var/lib/gideon-data-move/containers.after-stop
sudo test ! -s /var/lib/gideon-data-move/containers.after-stop
sudo touch /var/lib/gideon-data-move/stop.done
```

### Set aside

Rename `/data` on the same filesystem, which makes the set-aside immediate because nothing is copied; the set-aside path must be absent first. Leave `/data` absent so that provision creates it, and do not pre-create it:

```sh
sudo test ! -e /data.before-gideon-move
sudo test ! -L /data.before-gideon-move
sudo mv -T /data /data.before-gideon-move
sudo test ! -e /data
sudo touch /var/lib/gideon-data-move/aside.done
```

### Provision

From `/opt/gideon`, converge the volume and mount it. On a box that has not finished its first provision, `--only` refuses because its prerequisite has not converged, so run the whole provision there instead. Proceed only when `findmnt` shows `/data` as an XFS mount point on the data LV and its size is as expected:

```sh
cd /opt/gideon
gideon host provision --only disk-layout
# On a first-provision box, use instead: sudo python3 -m gideon host provision
sudo findmnt -rn -o TARGET,SOURCE,FSTYPE,SIZE --mountpoint /data
sudo lvs -o lv_name,lv_size vg_data
sudo touch /var/lib/gideon-data-move/provision.done
```

### Inventory the volume

Before the first copy, record the mounted volume's own sorted top-level names, because a volume previously built and left unmounted may already contain the owning application's data. Any name shared with the original survey stops the move; do not merge the trees. The owning operator reconciles the two copies by hand, keeping, renaming, or removing one, before inventory is repeated and the copy starts. Once the inventory is stamped, keep it, and after `copy.started`, do not re-inventory on a resume:

```sh
sudo bash -o pipefail -c 'find /data -mindepth 1 -maxdepth 1 -printf "%f\0" | sort -z > /var/lib/gideon-data-move/volume.before.nul'
set -o pipefail
sudo cat /var/lib/gideon-data-move/volume.before.nul | tr '\0' '\n'
sudo comm -z -12 /var/lib/gideon-data-move/entries.nul /var/lib/gideon-data-move/volume.before.nul |
    sudo tee /var/lib/gideon-data-move/shared-names.nul |
    tr '\0' '\n'
sudo test ! -s /var/lib/gideon-data-move/shared-names.nul
sudo touch /var/lib/gideon-data-move/inventory.done
```

### Copy

Stamp the start **before** the transfer, so that a resumed run knows the copy has begun and does not inventory the volume again. One `rsync` invocation copies the whole recorded entry list under the same names, preserving hard links even between different top-level entries, ACLs, extended attributes, sparse files, and numeric owners. `--files-from` needs explicit recursion. If interrupted, rerun this same `rsync` command. Keep the original survey and volume inventory:

```sh
sudo test -f /var/lib/gideon-data-move/inventory.done
sudo touch /var/lib/gideon-data-move/copy.started
sudo rsync -aHAXxSr --numeric-ids --from0 --files-from=/var/lib/gideon-data-move/entries.nul /data.before-gideon-move/ /data/
sudo touch /var/lib/gideon-data-move/copy.done
```

### Verify

With the application still stopped, make a second dry pass over **only the surveyed entries**. `rsync` must exit successfully and the itemized difference file must be empty. Then compare each entry's regular-file count and the sum of those files' sizes on both sides. Do not compare whole roots, because provision's directories sit beside the copies, and ext4 and XFS can report different directory sizes:

```sh
sudo test -f /var/lib/gideon-data-move/copy.done
sudo bash -c 'rsync -aHAXxSr --numeric-ids --from0 --files-from=/var/lib/gideon-data-move/entries.nul -n -i /data.before-gideon-move/ /data/ > /var/lib/gideon-data-move/verify.differences'
sudo test ! -s /var/lib/gideon-data-move/verify.differences
sudo bash -euo pipefail -c '
while IFS= read -r -d "" name; do
    before=$(find "/data.before-gideon-move/$name" -xdev -type f -printf "%s\n" | awk "{count++; bytes+=\$1} END {printf \"%d %.0f\", count, bytes}")
    after=$(find "/data/$name" -xdev -type f -printf "%s\n" | awk "{count++; bytes+=\$1} END {printf \"%d %.0f\", count, bytes}")
    printf "%q: before %s; after %s\n" "$name" "$before" "$after"
    test "$before" = "$after"
done < /var/lib/gideon-data-move/entries.nul'
sudo touch /var/lib/gideon-data-move/verify.done
```

### Start and accept

The owning operator starts their application and confirms it works on the moved data. Record that operator's confirmation and time in the move record. From this start onward, the application writes to the volume alone, so the rollback below is no longer safe:

```sh
printf '%s\n' '<operator confirmation and time>' | sudo tee /var/lib/gideon-data-move/accept.txt >/dev/null
sudo touch /var/lib/gideon-data-move/start.accepted
```

### Remove

Only after acceptance, confirm the data volume is still mounted, then remove the set-aside tree and the move record. A closing provision from `/opt/gideon` should report every step converged:

```sh
sudo test -f /var/lib/gideon-data-move/start.accepted
sudo findmnt -rn -o TARGET,SOURCE,FSTYPE --mountpoint /data
sudo rm -rf /data.before-gideon-move /var/lib/gideon-data-move
cd /opt/gideon
gideon host provision
```

### Roll back before the start

Rollback is available from the stop until the owning application starts on the moved data. Before **Set aside**, `/data` is still the original directory, and the owning operator can restart after confirming it is untouched. Once the application starts on the moved data, new writes exist only on the volume, so moving back would require its operator to stop it and perform and verify a reverse `rsync`, outside this rollback.

After **Set aside**, keep the application down. If `/data` is mounted, unmount it; if provision has not yet mounted it, confirm it is not a mount point and skip only `umount` in that case. In `/etc/fstab`, manually remove the complete managed block if present, comprising `# GIDEON BEGIN provision:disk-layout`, the UUID line between, and `# GIDEON END provision:disk-layout`. Provision will write the block again on the next successful move. Leaving it in place would mount the volume over the restored directory at reboot:

```sh
sudo umount /data                            # only when mounted
sudo findmnt --mountpoint /data             # expect no mount and status 1
sudoedit /etc/fstab
sudo sed -n '/# GIDEON BEGIN provision:disk-layout/,/# GIDEON END provision:disk-layout/p' /etc/fstab
sudo rmdir /data                            # only when the empty mount-point directory exists
sudo mv -T /data.before-gideon-move /data
sudo touch /var/lib/gideon-data-move/rollback.done
```

The `sed` command must print nothing before restoring `/data`. The owning operator then starts their application on the restored directory.

Keep the rolled-back record for review, and archive it under a new name before a fresh attempt so its `copy.started` stamp cannot be mistaken for the new move's state. Provision will report the occupied-`/data` refusal again until the move is completed. Any copies already on the volume remain there and will appear as shared names at the next attempt's inventory; reconcile them before copying.

## 9. Upgrading a shared prerequisite

This procedure upgrades a present Docker Engine, Compose plugin, NVIDIA container toolkit, or driver when provision or preflight reports one below the lock's floor or with closed kernel modules, or an apt rehearsal proposes upgrades or removals.

Read `host.lock` for the required floor and driver branch. Provision installs absent packages but does not upgrade a present prerequisite, so the package change comes before convergence from the release checkout. A driver at or above the branch with open kernel modules is accepted whatever its packaging.

A `reboot-required` row naming a loaded NVIDIA driver that differs from the installed module means the driver was upgraded without its reboot. Reboot in an announced window, then re-run provision so it reads the driver loaded after the change.

### Survey

Refresh apt's lists and rehearse the appropriate install before changing packages, reading every `Inst` and `Remv` line for dependencies and other packages on the box as well as the prerequisite. If apt cannot run, fix its refusal before proceeding.

```sh
sudo apt-get update -q
sudo apt-get -s install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo apt-get -s install -y nvidia-container-toolkit
sudo apt-get -s install -y nvidia-driver-pinning-<branch> nvidia-open
```

Run only the rehearsal for the prerequisite being upgraded, replacing `<branch>` with `host.driver.branch` from `host.lock` for a driver upgrade. Resolve any other proposed change with its owner before the window.

### Announce

Announce a maintenance window at least one working day ahead to users and every project sharing the daemon, because a Docker upgrade restarts every container on the box and a driver upgrade needs a reboot. Agree on the timing with the other projects' operators before starting. When `host provision`'s co-tenant guard names running containers, use that list to announce the window to their projects; `--acknowledge-disruption` acknowledges the disruption on the re-run but does not announce the window.

### Upgrade

During the window, choose the applicable sequence below. Stop if any command fails, and do not continue to provision until the package change succeeds, since provision does not upgrade a present prerequisite. Upgrade Docker's five packages together:

```sh
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
```

Upgrade the toolkit as one package:

```sh
sudo apt-get install -y nvidia-container-toolkit
```

For a driver, release the hold to allow the package change, install the branch pinning package before the driver, then restore the hold and reboot:

```sh
sudo apt-mark unhold nvidia-open
sudo apt-get install -y nvidia-driver-pinning-<branch>
sudo apt-get install -y nvidia-open
sudo apt-mark hold nvidia-open
sudo reboot
```

After a driver reboot, re-run provision (Converge, next) so its toolkit step regenerates the CDI specification when it no longer matches a fresh `nvidia-ctk cdi generate`.

### Converge

From the release checkout, re-run provision:

```sh
cd /opt/gideon
gideon host provision
```

After a driver or Docker change, verify the engine once services are running again:

```sh
gideon engine verify
```

A merged `host.minimums.*` or `host.driver.branch` bump makes provision and preflight refuse until this procedure is followed (`docs/runbooks/release-files.md §9`), because provision does not upgrade a present prerequisite itself.

## 10. Changing a moved box-wide setting

This procedure changes a moved box-wide setting or Docker address pool that GIDEON will not change, when provision, preflight, or `upgrade`'s provision stage reports one that falls short.

The row names the setting or key, the value found, and the value needed, so agree the value with the box's other operators before making the applicable change below. Then re-run provision from the release checkout.

### Time zone

If the host's zone should match `office.timezone` in `/etc/gideon/site.yaml`, change it with `sudo timedatectl set-timezone <zone>`; if the host's zone is right, correct `office.timezone` instead. Do this in an announced window because every timer on the box follows the zone, and a persistent timer can catch up once after the change.

### SSH login rule

The rule has three parts: no password login, no keyboard-interactive login, and no login as root from any source, by key included. An administrator signs in by key with an account that can `sudo`, and the server's console is not affected. Agree the change with the other operator before making it, since a password login or a root login may be theirs, and keep a working SSH session open until the end of this procedure.

Read the effective `passwordauthentication`, `kbdinteractiveauthentication`, and `permitrootlogin` values with `sudo sshd -T`. Each must read `no`. Find the lines behind them with `sudo grep -rniE '^[[:space:]]*"?(PasswordAuthentication|KbdInteractiveAuthentication|PermitRootLogin|Match|Include)' /etc/ssh/sshd_config /etc/ssh/sshd_config.d/`, then correct what the row names:

- **A value another file sets.** sshd keeps the first value it reads, so a line in a file whose name sorts ahead of `/etc/ssh/sshd_config.d/00-gideon-key-only.conf` wins over GIDEON's. Provision replaces OpenSSH's own default for root, `prohibit-password`, but not a value someone chose, so it refuses `PermitRootLogin yes` or `forced-commands-only` wherever the line stands. Remove the line or set it to `no`.
- **`PermitRootLogin` under a `Match` line.** A `Match` block overrides the general value for the logins it names, so any value there other than `no` lets root in from somewhere. Remove the line or set it to `no`.
- **Another `Include` line.** The only one may be the line Ubuntu ships in `/etc/ssh/sshd_config`, `Include /etc/ssh/sshd_config.d/*.conf`, ahead of any `Match` line there. Provision reads no other path, so it cannot tell what a further included file allows. Remove the line as described next.

To remove another `Include` line without changing who may log in, move the included file's lines into a file of their own under `/etc/ssh/sshd_config.d/`, in their order. If the `Include` stood under a `Match` line, write that `Match` line above them. Without it they apply to every login, and an `AllowGroups` among them would then bind every administrator. Name the file so that it sorts where the `Include` line stood. If the `Include` stood between two settings of `/etc/ssh/sshd_config` itself, no name can reproduce that place, so replace the `Include` line with the included lines where it stands, which keeps them under any `Match` line that enclosed it.

Before that edit, read `sudo sshd -T -C user=<account>,addr=<address>,lport=22` for a login the moved lines are meant to bind and for one they are not, adding `host=<name>` when a `Match` line names a host. Read both again after the edit and before the reload, and continue only when each reading is the same as before.

After any of these edits run `sudo sshd -t`, which prints nothing when the configuration is valid, then `sudo systemctl reload ssh`. Read `sudo sshd -T` again to confirm the three values, and sign in from a second terminal before closing the session you kept open.

### SSH range limits

The limits on a login from an `ssh_only_cidrs` range stand in `/etc/ssh/sshd_config.d/00-gideon-ssh-only.conf`, in one `Match Address` block that the `firewall` step writes. Provision opens port 22 to those ranges only while the block governs every login from them and sshd slows repeated failures, so another application's sshd setting can make the step refuse. SSH from the `lan_cidrs` ranges is not affected by the refusal. Agree the change with the other operator before making it, because the setting may be theirs, and keep a working SSH session open until it is done.

Read what sshd would apply to an address with `sudo sshd -T -C addr=<address>,lport=22`, using an address inside the range. The block needs `permitrootlogin no`, `allowgroups sudo` and no other group, `passwordauthentication no`, `kbdinteractiveauthentication no`, `pubkeyauthentication yes`, and `authenticationmethods publickey`. Then find the cause by what the row names:

- **A file holding a `Match`, `Include`, or `AllowGroups` line.** Find the lines with `sudo grep -rniE '^[[:space:]]*"?(Match|Include|AllowGroups)' /etc/ssh/sshd_config /etc/ssh/sshd_config.d/`. sshd takes most settings from the first `Match` block a login satisfies, so no file whose name sorts ahead of GIDEON's may hold a `Match` line; rename the other file so that it sorts later. The only `Include` line may be the one Ubuntu ships in `/etc/ssh/sshd_config`, ahead of any `Match` line there, because an included file cannot be placed in that order by its name. sshd adds up the groups of every block a login satisfies, so no other `Match` block may set `AllowGroups`; use `AllowUsers` or `DenyGroups` in that block, which can only narrow a login.
- **`persourcepenalties`.** Read the line of that name in `sudo sshd -T`. It must not be `no`, and neither its `authfail` nor its `noauth` value may be 0, because these slow a device that keeps failing to log in. A key the server refuses is counted under `noauth`, as a connection that ended without logging in. OpenSSH has it on by default, so remove the `PerSourcePenalties` line that turns it off.
- **`persourcenetblocksize`.** Its value before the colon must be 32, so that sshd counts each address on its own. A wider block would let one phone's failures turn away every device in the VPN pool.
- **`persourcepenaltyexemptlist`.** Each entry must be a plain address or a CIDR range that overlaps no `ssh_only_cidrs` range. A wildcard or a negated entry is refused, since provision cannot tell which addresses it covers.
- **A setting short in effect.** The row gives the setting, the value found, and the value needed. The `grep` above, with that setting's name in place of the three, finds the line that sets it.

Run `sudo sshd -t` after the edit, which prints nothing when the configuration is valid, then `sudo systemctl reload ssh`.

### Firewall default policy

Agree an announced window because this changes who can reach the box. Set the incoming default with `sudo ufw default deny incoming`, then read `sudo ufw status verbose` to confirm the active incoming policy is `deny`.

### Journald storage

Set `Storage=persistent` in the file the refusal names. Alternatively, when `Storage=auto` or unset, create `/var/log/journal` with `sudo mkdir -p /var/log/journal`. Run `sudo systemctl restart systemd-journald`, then read `sudo systemd-analyze cat-config systemd/journald.conf` to confirm the effective value. Containers keep running and the journal pauses briefly, so this change needs no maintenance window.

### Apt periodic triggers

Use `sudo grep -r 'Unattended-Upgrade\|Update-Package-Lists' /etc/apt/apt.conf.d/` to find the file setting the refused key to `"0"`, set that key to `"1"` there, then read `apt-config dump APT::Periodic` to confirm both triggers are on. No maintenance window is needed.

### Docker address pool

If the refusal names `default-address-pools` with another value, agree one pool with the box's other operators, because Docker allocates across every entry in that list and a second pool defeats the office's choice. Use one IPv4 range of /20 or wider, clear of every office network, for Docker to carve into /24 networks, and set `docker_address_pool` in `/etc/gideon/site.yaml` to that range. Remove the other entries from `/etc/docker/daemon.json` by hand, or have the other operator adopt GIDEON's range. Run `sudo systemctl restart docker` in an announced window because the restart reaches every container on the box, then re-run provision from the release checkout, which reads the single entry as its own.

### Changing or clearing Docker settings

Clearing `docker_address_pool` or `egress_proxy` in the site file leaves Docker's old values in `/etc/docker/daemon.json`. Changing or removing `registry` also leaves any old HTTP registry exception there. Before changing or removing an entry, agree on the edit with the operators of every project sharing Docker, since their image downloads or networks may depend on it. Announce the maintenance window as §9 describes.

During the window, edit `/etc/docker/daemon.json` by hand. Remove only entries GIDEON wrote and keep every other list member and setting.

- For `docker_address_pool`, find the member of `default-address-pools` whose base matches the old range. To change the range, set that member's base to the new range, so the one restart below applies it. To clear the key, remove that member.
- For `egress_proxy`, remove `proxies.http-proxy` and `proxies.https-proxy` if they still name the old proxy. To change the proxy, set both entries to the new URL instead.
- For `registry`, remove only the member of `insecure-registries` that GIDEON added for the old host, including its port if specified. If the step refuses a new HTTP registry because the list already contains other entries, add the new registry's host and any port to the list.

Run `sudo systemctl restart docker` during the window, then `gideon host provision --only docker-engine` to check the result.

### Containerd root

Work in an announced window because restarting containerd and Docker reaches every container, and do not edit `root` first.

Find the file setting the row's root, which is the one containerd runs with, by running `sudo containerd --config /etc/containerd/config.toml config dump | grep -E '^(root|imports)'` to see the root and the files `config.toml` imports. The root file is `/etc/containerd/config.toml` when the row names it; when the row names a file `config.toml` imports, `sudo grep -l '^root' /etc/containerd/conf.d/*.toml` finds it. Every step below that names the root file means that one file.

Measure the store under the named root with `sudo du -sb <named-root>` and check its snapshotter `snapshots` directory to determine which move below applies.

If the store is populated, follow `docs/runbooks/install-upgrade.md §7` by hand, substituting the named root for `/var/lib/containerd` throughout:

- At the survey, also save the root file beside the shipped copy with `sudo cp -p <root-file> /var/lib/gideon-store-move/root-file.saved`, before any change. When the root file is `config.toml`, the survey's own copy is that save.
- At the provision stage, set `root = '/var/lib/docker/containerd'` in the root file by hand before `gideon host provision --only docker-engine` under the same `policy-rc.d` hold, because provision does not rewrite a moved file.
- A rollback restores the root file from `/var/lib/gideon-store-move/root-file.saved` as well as `config.toml`. Continue only when `containerd config dump` reports the named root, not `/var/lib/containerd`.
- Finish the check, accept, and remove stages over the named root.

If the store is empty, run `sudo cp -p <root-file> <backup-path>` so there is a copy to restore, then set `root = '/var/lib/docker/containerd'` in the root file and run `sudo systemctl restart containerd` followed by `sudo systemctl restart docker`. To undo it, copy the backup back and run the same two restarts.

### /data mount

The `disk-layout` row names the `/data` mount's filesystem type and size, and the selected profile's data-volume floor. GIDEON does not change an existing mount, and a first run with a `/data` mount GIDEON did not build is `blocked` until `/etc/gideon/site.yaml` names the hardware profile whose floor judges it.

Agree a change with the mount's owner, who grows the volume or moves its data to a volume meeting the floor. Alternatively, the office sets `hardware_profile` in `/etc/gideon/site.yaml` to a profile this host satisfies. A filesystem of another type is reformatted only by its owner, after moving its data off, in an announced window. Then run provision from the release checkout.

From the release checkout, converge after any of the hand changes above:

```sh
cd /opt/gideon
gideon host provision
```

## 11. Removing GIDEON

This procedure takes GIDEON off a box after the office decides to remove GIDEON.

`gideon uninstall` removes the host state that carries GIDEON's ownership mark and reverts no setting another application may rely on. It runs unattended and asks nothing. Every stage reads before it acts, and networks are removed only once nothing is attached, so a container still using a network holds its removal until it leaves.

### Announce

Removal stops the whole stack, as an upgrade does, so announce it to every project sharing the daemon. Once users are on the box, use a maintenance window announced to them at least one working day ahead. A container on one of GIDEON's networks loses that network. Before anything stops, the run's `attached` row lists each container outside GIDEON's ownership mark, by network and project, including an application using GIDEON's engine. Tell their operators before the window.

### Choose plain or `--purge`

A plain run removes GIDEON's Compose projects: the stack, the drill, and the CI sibling. It also removes its `gideon-*` units and timers, and its firewall chain with its tagged jump from `DOCKER-USER`. Its block in `/etc/ufw/after.rules` goes too, with the `gideon-docker-user` unit and the installed `gideon` command. Its Docker networks are removed once nothing is attached. The run keeps `/etc/gideon`, GIDEON's directories under `/data`, the stack's volumes, and the drop-in files provision wrote, so a later install finds the configuration and data where they were.

`--purge` also removes `/etc/gideon` whole, including the site file, the secrets, the rendered tree, and the box's backup identity. It removes each directory `disk-layout` makes under `/data` and the stack's volumes, along with the four drop-ins that hold a GIDEON fact: the apt proxy file, the chrony sources file, the network wait-online drop-in, and the needrestart deferral file. Systemd reloads after its drop-in is removed, and chrony reloads its sources when its service is active. Apt and needrestart read their configuration at each run.

Both keep `/data` itself with its volume, mount, and `/etc/fstab` block, along with `/opt/gideon`, the `gideon` account, and every package. Docker's `daemon.json`, containerd's configuration, and the image store stay too, as does the firewall's default policy with the tagged `ufw` rules that admit SSH under it. The journald, SSH login-rule, SSH range-limits, and automatic-upgrades drop-ins also stay, since each holds a setting the box keeps. The range limits bind the logins those `ufw` rules admit, so the two stay together.

On the build box the registry and the CI runner are kept by their own installed state, including the registry's unit with `/data/registry`, and the runner's sudoers file with `/data/acceptance`. They stay under `--purge` too and on every later run.

A plain removal keeps `/etc/gideon/backup_age_identity`, so the box's own backup sets still open with it. After `--purge`, the sets pushed to the backup target open with the office identity kept in the office password manager.

### Run

From any directory:

```sh
gideon uninstall
```

Alternatively, run `gideon uninstall --purge`. The run removes the installed command, so every fix it prints, and every re-run after it, is the long form from the checkout:

```sh
cd /opt/gideon
sudo python3 -m gideon uninstall
```

Use `--purge` when the first run had it. A re-run finds nothing left to remove, prints every row `ok`, and exits 0. Keep the transcript because GIDEON's database goes with the stack, leaving the rows as the record of the removal.

### A network still held

The last row, `networks`, fails when a container is still attached to one of GIDEON's networks, and names it. Everything else is removed by then, so tell that container's operator and wait until it has left the network, then re-run from the checkout as above to remove the network.

### What stays

The closing `Kept:` line names what the command leaves. Remove the checkout with `sudo rm -rf /opt/gideon` once nothing more is needed from it. The `gideon` account, the packages GIDEON installed, Docker's `daemon.json` keys, and containerd's configuration are shared with whatever else runs on the box, so change or remove them only after agreeing it with the box's other operators. Unmounting `/data` and removing its `/etc/fstab` block is the data volume owner's decision, in an announced window.

## 12. A box that loses memory or a card

This procedure covers a GPU host below its selected profile's hardware floor when `gideon preflight` refuses on `hardware-profile`, or a model server pages after a card loss.

The shortfalls are fewer cards than the profile's count or less DRAM than its floor. `gideon install` and `gideon upgrade <tag>` run preflight first, so an upgrade's refusal here is before its checkout and nothing of the product has changed (§2). The row prints one fix: `Provide the hardware the profile requires, or set hardware_profile in /etc/gideon/site.yaml to a profile this host satisfies, then re-run preflight.` `gideon apply` runs no preflight and reads the memory table and the GPU record, so a site-file edit still converges after a lost DIMM. Between upgrades two page rules compare the host with the profile every minute: `Memory under profile` and `GPU count under profile` (`docs/runbooks/observability.md §4`). Each page names the reading and the floor, and `gideon status` lists them. On a no-GPU host the row passes as skipped.

GIDEON changes no hardware and selects no profile by itself, so confirm the loss with the reads below and agree the fix with the people under *Who decides* before converging from the release checkout.

### A lost DIMM

The shortfall reads `hardware-profile: refuse — DRAM is <kB> kB (<GB> GB), profile requires <floor> GB`. For a non-reference profile, `profile '<name>': ` precedes the shortfall after the dash. Every shortfall is joined in one row with `; `, followed by `Fix:` and the fix above.

Everything keeps running from the reboot that shows the loss, and `Memory under profile` fires at the first evaluation after that reboot, since it has no pending period. The stack's limits are still the profile's memory table: ceilings sized for the floor, whose sum may now pass the host. The `host-memory` row judges a fifth of whatever the host now reads, so the loss lowers that floor rather than tripping it, and the row warns without refusing. No limit shrinks by itself, so a store growing toward its ceiling with less host memory behind it risks the kernel's memory killer.

Read these as root:

- `MemTotal` in `/proc/meminfo`, for the DRAM the host now sees.
- `sudo dmidecode -t memory`, for the populated slots: a slot reading no module, or fewer populated slots than the box had.
- The `ce_count` and `ue_count` counters per controller under `/sys/devices/system/edac/mc/`, where the host exposes them. Also read `sudo journalctl -k -b`, the current boot's kernel log, for EDAC or machine-check lines.
- The server's management log, where a failed or disabled DIMM is logged at boot. On an HPE box, read the Integrated Management Log at the management interface.

### A lost card

The shortfall reads `hardware-profile: refuse — GPU count is <n>, profile requires <count>`, with the same non-reference prefix and fix as above.

The model server bound to the card by UUID stops. `Engine down` pages for the generator's card after five minutes, while `Target down` pages for the embedder's after ten minutes. `GPU count under profile` fires at the first evaluation that reads fewer cards while the DCGM exporter stays scrapeable (`docs/runbooks/observability.md §4`); while the exporter itself is down, `Target down` is the page and the count rule is quiet. The rest of the stack serves. With the generator's card gone, General is listed and a turn does not answer; with the embedder's card gone, work that embeds through it stops, including an index build in progress and, from the Research launch, each query's embedding.

Every render refuses on the GPU record: `the GPU record /etc/gideon/gpus.yaml names card(s) nvidia-smi -L no longer reports: GPU index <n> UUID <uuid>`. Its fix reads `Remove /etc/gideon/gpus.yaml as root, then run gideon render --diff to record today's cards and inspect the diff.` `gideon apply` is refused there, while `gideon upgrade <tag>` refuses at preflight before reaching render. Convergence stays refused until the card is back or a profile naming fewer cards is selected and the record is re-recorded. Removing the record alone (§1's GPU record paragraph) does not help on a profile naming more cards than the host has, because render then refuses on the position the profile assigns beyond the recorded count.

Read `nvidia-smi -L` against `/etc/gideon/gpus.yaml`: the missing UUID identifies the lost card's recorded position. Read `nvidia-smi -q` for the card that remains, `sudo journalctl -k -b` for the driver's Xid lines, and the management log.

### The repair, or a lower profile

The hardware owner replaces the DIMM or card in a maintenance window. Announce the window to every project sharing the box and, once users are on it, to them at least one working day ahead too, then converge below.

When the release's `models.lock` carries a profile with a lower floor, set it as `hardware_profile` in `/etc/gideon/site.yaml`, then converge below. `docs/runbooks/release-files.md §4` says what a profile sizes and how each value moves. The apply recreates every service whose limit moved, so this takes a window from go-live. The costs are a smaller memory table and a lower chunk ceiling for the index. A one-card profile puts both model servers on that card with a smaller cache pool, so fewer concurrent users. A profile the release does not carry is not an option on the box.

After a card, both paths require the GPU record to be removed and re-recorded first, as §1's GPU record paragraph says, because a replacement carries a new UUID. A profile naming fewer cards still meets the old record naming the lost card, which every render refuses whatever profile is selected. Re-recording the cards the host now has binds the profile's positions, and `gideon render --diff` shows what moves before the apply.

### Who decides

The office's hardware owner decides the repair, and the CSA decides a profile change, with the developer reading the lower profile's costs against the office's corpus and users. Before go-live, the developer alone decides.

After a card, the record's removal and `gideon render --diff` (§1) come before the block below, on both paths. Provision converges the host facts a changed profile judges, the data-volume floor among them, and apply converges the memory table and GPU bindings. Preflight then reads the row as a pass, while a non-reference profile warns instead, as its row says.

From the release checkout, converge after the hand change:

```sh
cd /opt/gideon
gideon host provision
gideon apply
gideon preflight
```

## 13. Administering the server from a phone over the VPN

This procedure lets an administrator reach the server's command line from a phone, through the office VPN, when no office computer is at hand.

The route is deliberately narrow, because a phone is easier to lose than a workstation and a command line on this server can reach client files. SSH answers only to an address inside the office's own networks or its VPN pools, so a phone has to join the VPN first. From the VPN pools a login needs a key, root is refused, and the account must be able to `sudo`. Any other account is refused even with a valid key.

### Prepare the phone

Use a key made on the phone for that phone alone, so that losing it means removing one line and no other device is affected. Choose an SSH app that keeps the key in the phone's secure hardware where the phone offers that, and that asks for a fingerprint, a face, or a passphrase each time the key is used. Do not copy a private key from a workstation to the phone, because a copied key cannot be revoked on one device and kept on the other. In the app's entry for this server, choose the key made on the phone as the only key the app offers.

Export the **public** key from the app. From an office computer, signed in as yourself, add it to `~/.ssh/authorized_keys` as one line, ending it with a label that names the device and the date:

```text
ssh-ed25519 <public key> <your name>-phone-<date>
```

### Open the route

Upgrade first to a release whose `config/site.example.yaml` lists `ssh_only_cidrs`, since an older release refuses the site file for a key it does not know. If the office's VPN pools cover more than 256 addresses, upgrade first to a release whose example site file states the 512-address limit, since earlier releases refuse a wider list. Add each of the office's VPN pools to `ssh_only_cidrs` in `/etc/gideon/site.yaml`. If the office has one pool, list just that one. Then run:

```sh
gideon host provision --only firewall
```

The step writes the limits, reloads sshd, reads the limits back, and opens port 22 to each listed pool last, so the port is not open to a pool before the limits hold for it. Existing SSH sessions stay connected. The row reads `applied` when the step changes the rules and `ok` when it finds them in place. When the limits cannot hold, the row refuses and names what stands in the way, and §10's *SSH range limits* gives the fix. The step also removes the firewall allows it had made for the listed pools, including one that was open before. It leaves a rule that someone else added, and no rule is enforced while ufw is inactive, so read `sudo ufw status` before relying on the port being closed.

Connect the phone to the VPN and log in with your own account. Then turn the VPN off and try again over the mobile network: that attempt must fail. If the login fails on the VPN while the row reads `applied` or `ok`, the office's perimeter firewall may be refusing traffic from the VPN pools, which is a question for whoever runs it.

### When a login is refused for a while

sshd counts, by address, the connections that end without logging in, a key the server refuses among them. An address that runs up many of them in a short time, as an app retrying in a loop does, is turned away: the app then reports that the connection closed before any login. Other addresses are not affected, and the refusal ends by itself, so wait a minute or two before trying again. Each attempt made meanwhile with the wrong key or account lengthens the wait.

An app that offers several keys in turn may be cut off with "Too many authentication failures" before it reaches the right one, because each refused key counts as a failed attempt. Use the one-key setting in *Prepare the phone* above.

### When a phone is lost

From another device, sign in as yourself and remove that phone's line from `~/.ssh/authorized_keys`. The key stops working at the next connection. A session already open is not closed by the edit, so list the sessions with `loginctl` and end the phone's with `sudo loginctl terminate-session <id>`. Ask whoever runs the VPN to revoke the phone's access there as well.

To close the route for every device, remove the pools from `ssh_only_cidrs` and run the provision command above again. It closes port 22 to the pools before it removes the limits.

### When SSH does not answer at all

Use the console of the server's management controller, the BMC, a separate interface on the server with its own network address and its own password. It shows the screen and keyboard whatever the state of the network or sshd, so it is the way back in after a mistake in the firewall or in sshd's configuration. Keep its address and password where an administrator can reach them without the server.
