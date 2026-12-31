# The release's files

This runbook explains the committed files named by a refusal, what each holds, and how each changes. Follow the numbered section named by the command, make the stated correction, then run that command again.

## 1. What the release ships, and who edits what

Every file in this runbook is release content. The office edits `/etc/gideon/site.yaml` and the supplied secrets under `/etc/gideon/secrets/`; it does not edit files in the install home. A value in a release file changes in a release, usually through a pin-watch pull request. Provision brings the box's host layer to its target state, and apply brings the running stack in line with the site file and verifies it.

A refusal at `host provision`, `preflight`, `apply`, `models pull`, `upgrade`, or `gideon proposals` saying one of these files is missing, unreadable, or invalid means the copy in `/opt/gideon` differs from the release tag. Run `git status --short` there to see the changed file. The install directory's owner restores that file from the release tag or clones the tag again, then repeats the refused command. When the refusal says the file is unreadable due to permissions and `git status --short` shows it unchanged, the copy already matches the tag, so restore read access to the file and traversal access to its parent directories for the account running the command instead.

## 2. `host.lock`

This file records the operating-system release, the kernel tested, the NVIDIA driver package and branch, and the driver version reached on the reference box. It also sets minimum versions for Docker, Compose, and the GPU toolkit. The remaining records identify the release registry image, the self-hosted CI runner's release and its checksum, the dated acceptance-machine image and its checksum, and the reference box's storage-controller and virtual-disk facts.

`host provision` converges the host to these records, and `preflight` refuses when the lock is missing or invalid. Provision installs an absent package; a present one below a minimum, or a driver below the branch's floor or with closed kernel modules, is a refusal. A person upgrades it by `docs/runbooks/install-upgrade.md §9`. A driver proposal does not mark a version tested: move that record only after the reference box has converged on the version.

A refusal saying the lock is missing, unreadable, or invalid is fixed by restoring `host.lock` from the installed release tag, then running the refused command again. The person changing the file in a pull request corrects the named key so the lock keeps the records this section lists, then runs the command again.

## 3. `images.lock`

Mirrored images are pinned by their upstream tag and the digest of the published image index. The four GIDEON-built images are pinned by their base image and digest, build inputs, an input digest, and the digest actually pushed to the release registry. The build inputs are the build arguments and, for `gideon-parse`, four build files. Two list the Python packages with their digests. `model-files.txt` pins the OCR model files and `fetch-models.py` fetches them at build time. The input digest covers all four files, so changing any of them requires a rebuild.

The model pins are unwatched because the RapidOCR pin in `requirements.txt` determines them. The build's smoke command checks each URL and digest against the installed package's record.

`registry mirror` copies the pinned image digests. After a release changes an image pin, `apply` recreates the affected service. The build box is the host declared through provisioning to make the acceptance VM, serve the release registry, and run the organisation's CI runner. Complete a built-image change there using [the built-images procedure](built-images.md); a pull request alone does not build or publish the image.

A refusal saying the lock is missing, unreadable, or invalid is fixed by restoring `images.lock` from the installed release tag, then running the refused command again. The person changing the file in a pull request corrects the named key so each pin keeps its mirrored or built form as this section describes, then runs the command again.

## 4. `models.lock`

The hardware profiles contain the minimum host requirements checked by `preflight`. The lock ships two profiles: the reference `2x96v-256d` and the trial profile `1x32v-120d`, whose `corpus_line` is `scotus`. Each profile selects models by repository and revision, records the digest and size of every file to fetch, assigns each model to a GPU, and carries the engine settings used to serve it. The profile's memory table gives each known Compose service its memory limit and names the model role for services that load a model. Its required `chunk_guards` block holds the serving ceiling, build refusal, and resident bytes per chunk derived from the memory table's Qdrant row.

A profile may name a corpus line with `corpus_line`. The name is lowercase words and digits joined by single hyphens. The name `default` is reserved, and an absent key selects the unnamed default line. The reference profile omits this key.

The profile names a line of lockfiles, whose courts and source pins are defined by the lockfiles. It does not fix the line's membership or one label. The site's existing `hardware_profile` selects the profile.

Preflight, index builds without an explicit label, and the CI sibling's default eval sample read the newest committed lockfile on that profile's line. Install and an explicit index build refuse a label on another line.

A quarterly cut adds files without editing `models.lock`. Every committed line must be named by a profile, and every profile's line must have a committed lockfile. Follow `docs/runbooks/release-files.md` §10 for cuts.

A profile may also name its embedding space: `id`, the space's name; `role`, the model that embeds into it; `revision`, the role's pinned revision the id was typed for; and `dimensions`, the vector's width. Every stored vector belongs to that space, so a person moves the id in the same change whenever the embedding model, any of its weight files, the dimension, or the precision changes. The id is lowercase words and digits joined by single hyphens, and the role must be one of the profile's models.

A profile may also carry its co-tenant reserve, `cotenant_reserve_gb`, which records the whole decimal gigabytes GIDEON leaves unclaimed at each GPU position for whatever other application an office installs. A position not named reserves nothing. A test holds each card's model-server budgets, their `gpu-memory-utilization` fractions of the card, plus its reserve within the card's size.

A profile may also carry its client reserve, `client_reserve_seqs`, which records the whole number of the generator's sequences GIDEON leaves for whatever client an office connects to the engine. It must be at or below the generator's `max-num-seqs`. A test holds GIDEON's widest batch, the session ceiling of the turn harness's service door, plus the reserve within that cap. An absent key reserves nothing. `engine verify`'s `sequence-cap` row reads the running engine's cap against the lock's and names `apply` when they differ.

The top-level `unserved` section pins each model a GIDEON service loads itself from the weights tree and no GPU server serves. It belongs to no profile, so every host fetches these models. Each entry is keyed by a lowercase hyphenated name that is neither a profile's model role nor a candidate's name. It holds exactly `repo`, `revision`, `follows`, and `files`, and the loader refuses `gpu`, `serve`, and `role` there. `follows` is the branch or tag that the package reading the model asks for. A person moves it when that package's pin moves. The pin watch resolves that ref and moves `revision` and `files` alone.

`models pull` fetches and verifies exactly the files named by the selected profile and by the `unserved` section. It does not select additional files from a model repository.

On the build box the lock may also carry a `candidates:` map of A/B weights. Each entry is keyed by a lowercase hyphenated name that is no profile's model role, and holds `repo`, `revision`, `serve`, and `files` as a profile's model does, but no `gpu`, plus the `role` it stands in for. `models pull <candidate>` pulls the selected profile's files, the unserved models', and then that candidate's. The bare `models pull` keeps a candidate while its block is in the lock and removes its files once the block is deleted. A released lock carries no candidate.

A refusal saying the lock is missing, unreadable, or invalid is fixed by restoring `models.lock` from the installed release tag, then running the refused command again. The person changing the file in a pull request, or on the build box the person who added a `candidates:` block to a working copy, corrects the named key so the lock keeps the rules this section states, then runs the command again.

### 4.1 What the profile sizes, and how each value moves

A hardware profile is a tested configuration that the site file selects by name. The name summarizes the GPU layout and DRAM floor, and preflight reads the requirements from the profile's `requires` block. The platform must match exactly, and the block sets minimums for card count, VRAM per card, DRAM, and data-volume size. The `requires.gpu.cards` list has at least one entry, each with a `model`, an `architecture`, and a quoted `compute_capability`.

Preflight judges the first positions in the GPU record up to the required count, uses the current GPU order when the host has no record, and reports any unused positions. A card's reported name matches an entry when it equals the entry's model or begins with that model followed by exactly one space, which allows different editions of the card. The lock loader rejects duplicate models and entries that are editions of another entry so a reported name can match at most one entry. Each judged card must match its entry's architecture and compute capability exactly. A host with a mix of admitted cards passes when each judged card matches its own entry and the host meets the other requirements. Resources above the minimums leave the selected profile and its settings in effect.

Cards carry the model set and the settings an eval measures. RAM carries the memory table and the chunk guards derived from its Qdrant row, so a RAM change moves both through measurement and a card change needs an eval run.

| Value | Where it lives | On a smaller box |
| --- | --- | --- |
| **The trial profile `1x32v-120d`** | The second `profiles:` entry in `models.lock` admits either the NVIDIA RTX PRO 4500 Blackwell or the NVIDIA GeForce RTX 5090. It requires one GPU with at least 32 GB of VRAM and a host with at least 120 GB of DRAM and 600 GB of data storage, all in decimal GB. It serves `google/gemma-4-12B-it-qat-w4a16-ct` and `Qwen/Qwen3-Embedding-0.6B` on GPU 0 at fractions `0.7709` and `0.1491`, and the embedder's cache is capped at `604328510` bytes. The input windows are 262,144 and 4,096 tokens. The generator's cap is 20 sequences with a client reserve of 5, and the co-tenant reserve is zero. Its embedding space is `qwen3-embedding-0-6b-1024-bf16`, its Qdrant row is 4 GB, and its chunk guards are 3 million serving, 2 million build refusal, and 1,200 resident bytes per chunk. Its `scotus` corpus line covers the Supreme Court alone. | The figures are derived starting values. Evaluation used a capped 32 GB share of a larger Blackwell card. Driver behaviour and container access through the Container Device Interface (CDI) are still unverified on the GeForce RTX 5090. An install depends on host-memory and corpus-footprint measurements and acceptance on an admitted card. The embedder shares the generator's card, so the profile reserves no GPU memory for another application. It pins no reranker, so it renders none and its turn runs without the rerank stage. The trial's quality claim comes from its own evaluation on the stated hardware. |
| **Cards: GPU identity and count** | The reference's only entry under `requires.gpu.cards` in `models.lock` is the NVIDIA RTX PRO 6000 Blackwell, any edition, with Blackwell architecture and compute capability `12.0`. The minimum `requires.gpu.count` is 2 and `requires.gpu.vram_gb` is 96 decimal GB per card. `requires.platform` is `x86_64`. | A smaller box needs a profile whose admitted entries match the cards it will use and whose minimums fit its resources. |
| Generator weights, card assignment, and `gpu-memory-utilization` | `models.lock` → `models.generator`: pinned weight files, `gpu: 0`, fraction `0.92`. Render passes the flags to the model server. | Keep the evaluated weights to keep the model set. The fraction budgets that share of the card as the server reports it; the KV pool is what remains after weights. Re-cut the fraction on a smaller or shared card and measure the resulting concurrent capacity. A release test holds each card's server fractions plus its reserve within that card. |
| Embedding server fraction | `models.lock` → `models.embed`: `gpu: 1`, `gpu-memory-utilization: 0.25`, and the KV cache bound `kv-cache-memory-bytes: 6039797760`. Render passes both flags to `gideon-embed`. | The same card-share rule applies. The fraction is the budget a start is judged against and the embedder's line on the card, but it does not hold the running server, whose first batched request takes about a gigabyte of working memory the start does not count. The byte bound holds the KV cache to five 8,192-token windows, enough because a step with chunked prefill off takes at most one window, so the hold through a bulk embed stays a gigabyte under the line. On a smaller or shared card, re-cut the bound in whole windows and measure the hold through a bulk embed. |
| Reranker fraction | `models.lock` → `models.rerank-2`: `gpu: 1`, `gpu-memory-utilization: 0.1667`, and the KV cache bound `kv-cache-memory-bytes: 4831838208`. Render passes both flags to `gideon-rerank-2`. | The embedder's rule applies: the fraction budgets the start and is the reranker's line on the card, and the byte bound holds the cache to four 8,192-token windows, its high-water mark over three forty-pair requests a gigabyte or more under the line. On a smaller or shared card, re-cut the bound in whole windows and measure that mark on a fresh start. A profile may pin no reranker; it then renders none and its turn runs without the rerank stage. |
| `max-model-len` | The models' `serve.flags` in `models.lock`: generator `262144`, embedder and reranker `8192`. | The generator's native window does not shrink with the card. The embedder's input window and the reranker's, which holds a whole chunk with its query, instruction, and template, are recorded decisions, not a hardware formula. |
| Generator scheduler settings | `models.lock` → generator `serve.flags`: `max-num-seqs: 96`, `max-num-batched-tokens: 8192`, `long-prefill-token-threshold: 4096`. | These are starting values measured against the KV pool (E46). Re-measure when that pool or concurrent capacity changes, and re-cut the client reserve with the cap. |
| Co-tenant GPU reserve | `models.lock` → `cotenant_reserve_gb`: reference positions `0: 0`, `1: 30` decimal GB. | The reserve is a ruling for each card, corrected by measurement (E6). An unnamed position reserves zero, and its reserve does not grow automatically with a larger card. |
| Client sequence reserve | `models.lock` → `client_reserve_seqs`: the reference's figure is the generator's `max-num-seqs` less GIDEON's widest batch, the session ceiling of the turn harness's service door. | Re-cut with `max-num-seqs` whenever the KV pool changes, a starting value with the cap it is cut from (E46). An absent key reserves nothing. |
| Embedding space | `models.lock` → `embedding_space`: the reference records the embed role, 1024 dimensions, the space id, and the `embed` pin's revision the id was typed for. Embed `serve.flags` fixes its precision and returned width. | Move the id only when the embedding model, a weight file, dimension, or precision changes. A different space is a different index; vectors from the two spaces never mix. The committed-lock test holds the block's `revision` equal to the pin's, so a pin-watch bump is a proposal whose checks stay red until a person moves the id and the block's `revision` together on the branch. |
| GPU record and CDI device names | Host fact `/etc/gideon/gpus.yaml` binds card positions to UUIDs. Render emits `nvidia.com/gpu=<UUID>` device names. | These are read from the installed host and are not scaled or set by the profile. |
| **RAM: `dram_gb`** | `models.lock` → `requires.dram_gb`: the reference requires 256 decimal GB. Preflight compares it with `MemTotal`. | This is a minimum named by the profile, not a limit or an automatically chosen row. |
| Compose memory limits | `models.lock` → `memory`, rendered as exact decimal-byte `mem_limit` values. The footprint rows size Postgres, Qdrant, the frontend, generator, and the Caddy/registry/SearXNG group; other rows start at the smallest whole GB at least four times each service's fourteen-day working-set peak, with a 1 GB floor. | Re-measure every row (E9). Generator, embedder, and reranker rows also account for the page cache of their roughly 31 GB, 15.1 GB, and 8.06 GB weight files, so those model-sized rows do not shrink just because host RAM does; store rows can. The 12 GB rows of `gideon-parse-1` and `gideon-parse-2` hold one parse's 8 GB memory bound, its scratch area and shared memory, which count against the container, and room for the server; they follow the parse bounds, not host RAM. These are ceilings, not an additive host-RAM requirement. |
| OpenSearch heap | `gideon/host/render/opensearch.py` and its service block set the heap to half the OpenSearch memory row, rounded down to MiB and capped at 31 GiB. The no-GPU heap is 1024 MiB. | **Self-scaling** with its row on a GPU host. The heap is held at startup, and the no-GPU figure is a floor. |
| Swap ceiling | `gideon/host/render/compose.py`: Qdrant, OpenSearch, and the two parse containers receive `memswap_limit` one 4 KiB page above `mem_limit`. | **Self-scaling** with each service's memory limit. Other services keep Docker's default swap allowance. |
| Available host-memory floor | `gideon/host/checks/capacity.py` sets the floor at one fifth of host `MemTotal`, judged against `MemAvailable` now and its fourteen-day low. | **Self-scaling** with host RAM. Falling below it warns and calls for re-weighing the limits. |
| Chunk ceiling and build refusal | `models.lock` → `chunk_guards`: `serving_ceiling_million_chunks`, `build_refusal_million_chunks`, and `resident_bytes_per_chunk`, each a positive whole number. The pin watch patches each scalar value-only. | The ceiling is Qdrant's RAM row in bytes ÷ resident bytes per chunk, expressed in millions. The build refusal is ceiling ÷ 1.5. The loader accepts each guard at or below its formula's whole-number floor. Derive the guards from RAM, and do not derive them from corpus size or scale them down to a smaller corpus. Re-measure the per-chunk figure at the space's dimension and precision (E9). The ceiling is held by `index build` and `index promote` across every resident generation, including live, built, and retired generations until `index gc` drops them. Both commands also count the room uploads have reserved and the room an admitted build holds while it builds, each at the larger of that figure and its store points. Retire an unwanted built generation with `gideon index retire <generation>`. The next `gideon index gc` drops its stores. |
| Free-space reserve for a new index generation | `gideon/host/index/reserve.py` sets `BUILD_RESERVE_RATIO` at 5/4. `gideon index build` refuses when free space under `/data` is below that line, and skips the judgment when the collection has no promoted generation. | **Self-scaling**: require at least 1.25 times the live generation's measured bytes free. |
| Worker job slots | `gideon/host/render/worker.py`: `WORKER_CONCURRENCY` starts at 4. | This is a starting value until a bulk build measures one. It does not follow the profile automatically. |
| Frontend worker and file-size limit | `gideon/host/render/services/open_webui.py` runs one frontend worker. The planned per-file limit is 200 MB and has not landed. | The one worker is a recorded decision and does not move with RAM. The planned file limit is a product rule, not a profile value. |
| **Disk: `data_volume_gb`** | `models.lock` → `requires.data_volume_gb`: the reference requires 4000 decimal GB, checked against `/data`'s size. | This is a minimum and a capacity starting value under the corpus footprint rule. Correct it from the measured footprint. It follows the corpus, not the hardware. |
| `gideon-ci` sibling memory rows | `gideon/host/render/ci.py` sets its own Postgres 1 GB, Qdrant 2 GB, and OpenSearch 6 GB limits, and its engine relay's 128 MiB. | They belong to the build-box sibling, not the production profile, and they do not move with it. |

Preflight judges the `requires` minimums and exact matches. Render reads the memory table and model-server fractions, while the embedding space stays in the profile for index consumers. The command `index build` reads the chunk guards and, with preflight and the data-volume alert, the reserve rule.

## 5. `config/egress.yaml`

The allowlist groups destinations by the work that needs them:

- `host-provisioning` serves `host provision`: the operating-system, driver, and Docker packages, the CI runner, the registry image and the images mirrored from Docker Hub and NVIDIA's registry, and the acceptance-machine image.
- `install-upgrade` serves installation and upgrade: model downloads and the images published on GitHub's registry. `models pull` prints any host a download traverses that this group does not cover.
- `corpus` serves corpus acquisition: the hosts the worker may reach, through GIDEON's egress service on port 443 alone. Every corpus `base_url` and `mirror_url` host is therefore in it, and every corpus URL is HTTPS. A redirect to a host outside the group is refused, and the egress service's log names that host.
- `image-build` serves the package downloads made while building GIDEON's own images on the build box; an office does not build them.

`preflight` probes the `host-provisioning` and `install-upgrade` groups. Allow the listed destinations through the office proxy or firewall.

A refusal saying the allowlist is missing, unreadable, or invalid is fixed by restoring `config/egress.yaml` from the installed release tag, then running the refused command again. The person changing the file in a pull request corrects the named key so each group keeps a non-empty list of hosts, each with its host and probe URL, then runs the command again.

## 6. `courts.yaml` and its hand table

`courts.yaml` maps each CourtListener court identifier to its circuit, state, level, and name. The site's `jurisdiction` identifiers are looked up here. If an identifier is absent, `preflight` reports the nearest identifier at the required level.

`preflight` also reads the newest committed lockfile's `courts[]` on the selected profile's line: it refuses a home circuit or district absent from a tier the lockfile carries, and warns when the tier has not shipped or none of a home state's appellate courts is in the lockfile.

The generated map comes from CourtListener's bulk courts CSV and the hand table at `tools/courtmap/geography.yaml`. A maintainer runs `python3 -m tools.courtmap --csv <courts-YYYY-MM-DD.csv.bz2>` by hand; the generator does not fetch data and is not run on a box. The hand table has five parts: state-to-circuit assignments, federal-court assignments, state-court placements, deliberately unplaced codes, and reviewed corrections. A state-coded court not placed by the table is a deliberate generator failure that must be reviewed before the map is regenerated.

If a box refuses `courts.yaml`, restore the file from the installed release tag; do not regenerate it there. If the generator refuses, update the hand table only after reviewing the court's placement, then regenerate and verify the map.

## 7. `config/triggers.yaml`

This file lists improvement triggers, each with a condition and one of three states: `watching`, `acted`, or `retired`. A state changes only through a pull request, so the release history records each decision.

A condition is one clause, `all:` with a list of clauses that must all hold, or `any:` with a list of clauses of which one is enough. A condition names one of the two words, and a clause inside the list never names either.

`gideon proposals` reads the registry and reports which watching triggers meet their conditions and which remain unmeasurable. A refusal naming the file, from `gideon proposals` or `gideon status`, is fixed by restoring it from the installed release tag, then running the command again. The person changing the file in a pull request corrects the named key so the entry keeps the states and the condition grammar above, then runs `gideon proposals` again.

## 8. `config/challenger.yaml`

This file names the challenger: at most one configuration experiment, run beside the release's configuration on the build box's CI sibling so both are recorded paired. The entry names the experiment, the subject it changes, the release's value, the challenger's value, and the date and pull request or tag that set it; a null `challenger` means none is set and nothing runs. The file changes only through a pull request. A challenger found better is promoted by a pull request that changes the product's own configuration and this file together, so the challenger never reaches production by itself.

`gideon eval run --challenger --stack ci` reads the file on the build box alone, where the nightly timer runs it after the nightly suites if the last suite exits zero. A failed pair never fails the timer's unit. The command `gideon proposals` reads it there too, showing the newest pair's figures and the paired statistic over up to five nights of one release. An office's box receives the file and does not read it.

A refusal naming the file is fixed by restoring it from the installed release tag. The person changing the file in a release corrects the named key so the `release` value is the one the release runs and the two values name the same kind of setting, then runs the command again.

## 9. The Monday review of pull requests

The maintaining office reviews the open pin-watch and Dependabot pull requests on GitHub each Monday. Read the PR's title for its pin, find its row below, and merge only when the hosted `checks` job is green and the whole test suite is green on the box. On a pull request the hosted check runs a reduced gate, the lint, the type checks, and the tests that name a pin file, a render fixture, or a workflow file, because the whole suite takes longer than the check's thirty minutes on a hosted runner. Before merging, run `python3 -m tools.gate --all --masked` on the box in a checkout of the branch brought up to date with `main`; CI on `main` runs the whole suite again after the merge. A "Merge when green" row below means green on both.

| The pull request | What you do on GitHub |
| --- | --- |
| Dependabot: the `toolchain` group (`ruff`, `mypy`, `pytest`, `pytest-xdist`), a GitHub Action | Merge when green. An Action needing a newer runner waits for `host.gh_runner`. A `requirements-dev.txt` bump makes every branch in progress rebase onto `main` before its gate can pass. |
| Dependabot: `playwright`, `PyYAML` | Leave open until a planned change takes it up. Each needs a companion change before its checks pass. |
| `images.prometheus`, `grafana`, `node-exporter`, `dcgm-exporter`, `postgres-exporter`, `cadvisor`, `blackbox-exporter` | Merge when green. The observability services move at the next release's upgrade. |
| `images.loki` | Leave open until the bumped image has been tried on the box, because Loki refuses to start on a setting its version does not know and the hosted checks start no container. Run the bumped image over the branch's rendered `loki/config.yaml` with `-verify-config`, then apply the branch and see the service healthy and the `Loki` data source's health check pass in Grafana. Merge after both. A move to the 4.x line also needs its release notes read for removed settings and renamed figures. |
| `images.caddy`, `images.searxng`, `images.qdrant`, `images.vllm-openai`, `images.open-webui`, `models.*` except `models.unserved.*` | Leave open until a release plans for it. These recreate a service a user's turn uses. A hand merge changes the recreate set of every branch in progress. Plan a change for the bump to move one sooner. A frontend bump goes to the developer. Its cycle proves the frontend's contract modules by hand on the bumped pin before its land, since the contract job runs only after the push: from the bump's checkout, `python3 -m gideon registry mirror --to 127.0.0.1:5000` puts the bumped image in the loopback registry, then `sudo python3 -B -m unittest tests/contract/owui_apply_manifest.py tests/contract/owui_legal_pipe.py tests/contract/owui_reconcile_tables.py tests/contract/owui_files_matters.py` runs the four modules on the system daemon. A model bump follows `model-upgrade.md` §2. A generator bump that moves `generation_config.json`'s digest turns the gate red until `gideon/turn/generator.py`'s sampling entry, every named set in it, is read again from the new snapshot and its model card. An engine bump proves both model servers by `docs/runbooks/model-upgrade.md` §§5–8 before merging. |
| `models.unserved.*` | Leave open until a planned change takes it up. Prove it on the box with a `models pull` from the branch and with the service that reads the model. For a `models.unserved.docling-layout` move, run `tests/contract/pdf_layout_program.py` in the `gideon-ci` sibling's `gideon-parse-1`, where the weights are mounted, before merging. The new files reach a box at its next `apply`, which restarts nothing for them. |
| `images.postgres`, `images.gideon`, and their build arguments | Leave open until a planned change takes it up. Checks stay red until the image is rebuilt on the box (`built-images.md` §2). Postgres is user-facing. |
| `images.gideon-parse` and its `DOCLING_VERSION` argument | Leave open until a planned change takes it up. A Docling move needs its package files resolved again with `python3 -m tools.imagebuild gideon-parse --resolve` before the image is rebuilt on the box (`docs/runbooks/built-images.md §2`), and the checks stay red until then. If the resolution moves RapidOCR, re-read the unwatched pins in `model-files.txt` before rebuilding. The smoke command checks them against RapidOCR's model record. Prove the parse service on the rebuilt image before merging. A Docling move proof runs the page contract, `tests/contract/pdf_pages.py`, in the rebuilt image. A Docling move proof also runs the layout program, `tests/contract/pdf_layout_program.py`, in the sibling's `gideon-parse-1` on the rebuilt image. |
| `images.opensearch` | A new base digest under the same tag merges after the box rebuild (`docs/runbooks/built-images.md §2`). A version move waits for the matching plugin release; the hosted checks stay red until both plugin arguments are typed from that release's page and the image is rebuilt on the box. |
| `host.registry_image`, `host.acceptance_vm_image` | Merge when green. The registry moves at the next provision; the VM image at the next acceptance run. |
| `host.gh_runner` | Merge when green, then provision the box within thirty days to update both its runner instances. |
| `host.driver.branch`, `host.minimums.*` proposals | Leave open until the box runs the new version. Merging first makes preflight and provision refuse until the box is upgraded by `docs/runbooks/install-upgrade.md §9`. Close a version you decide to skip. |

**Closing declines.** Closing a PR unmerged tells the watch that bump was declined; it proposes nothing else for that pin until upstream moves again. Say why in a closing comment.

**How to merge.** Use **Rebase and merge** to keep `main` linear. The watch's commit subject is the PR title and may be long; keep it. GitHub deletes the branch after the merge when automatic head-branch deletion is enabled, and the watch recreates it when that pin moves again. The decline remains in the closed PR. Afterwards, bring the primary checkout up to date:

```bash
cd ~/src/GIDEON && git pull --ff-only
```

If the merge changed `requirements-dev.txt`, rebuild that checkout's development environment. A release that finds `main` moved during its final fast-forward rebases again.

**When a PR shows a conflict.** Watch branches regenerate the same render fixtures, so one merged bump or a release touching a lock can make the others conflict. Do not resolve a watch branch's conflict by hand: the watch can replace that commit. Let Monday's scheduled watch run rebase open branches onto `main`. If a green PR is urgent, use *Actions* → *pin watch* → *Run workflow*, choose `main`, leave the dry-run option unticked, and run it. From a shell:

```bash
gh workflow run pin-watch.yml -f dry_run=false
```

Merge the next PR when its checks are green again.

**A watch run costs hosted minutes.** It rebases every open watch branch, and each rebase reruns that PR's `checks` job. With many PRs open, extra dispatches can exhaust the organisation's Actions minutes and stop CI. Merge one conflicting PR a week after Monday's scheduled rebase; dispatch between merges only for an urgent green PR. A PR GitHub shows without a conflict can be merged at once, because CI on `main` checks it again.

## 10. `corpus/lockfiles/`

A corpus lockfile pins every byte of the legal corpus a release installs. `corpus-YYYY-MM-DD.yaml` names, for each source, the upstream snapshot's date, its base URL and optional `mirror_url`, the digest of its sidecar, and for case law the courts the corpus covers. The directory beside it holds one `<source>.sha256` sidecar, one `path  sha256  size` line per file, and the index documents the cut read to choose those files. The directory's `README.md` states the rules.

A maintainer writes a lockfile with `gideon corpus cut` on the box, then commits the new files in a release. For a fetched source, the command fetches through the worker anything the box does not already hold; for a captured source, it copies the maintainer's saved page into the snapshot directory. It hashes every file itself, writes the lockfile, and records the cut. A second run against the same state on that line writes nothing and names the lockfile that already pins it. Nobody edits a lockfile or a sidecar by hand. The one exception is a fetched source's `mirror_url`, set when the same pinned files are served from a mirror in the egress allowlist's `corpus` group; every digest and size must still match. A captured source has no mirror.

A weekly timer, `gideon-upstream-watch.timer` on Monday at 06:30 office time, runs `gideon corpus watch`, which a maintainer may also run by hand. It reads each fetched source's index through the worker, as the cut does, and records an `upstream_observations` row. The row reads `observed` with the newest snapshot date upstream publishes, or `unanswered` with a reason when the source, the fetch, or the worker did not answer.

For a captured source, the watch records the newest snapshot date already bound to a lockfile on this box, using the page's address as provenance, even when the worker is stopped. If the source is not yet cut or installed here, it prints that fact and writes no observation for it.

The watch exits 1 when any source went unanswered. A newest date that no recorded lockfile pins is an upstream notice. The run prints the cut to run. The notice pages once on the maintaining office's box, the only box where `gideon proposals` marks it `fired`. The `upstream` section lists it on every box until a cut or an install records a lockfile that pins it. A captured source raises no notice. The watch fetches no corpus file and does not cut; a person runs `gideon corpus cut` in a window they choose. It holds the same corpus lock as the cut, so one waits for the other.

**The treatment table's capture**

Before a full cut, save the Constitution Annotated's [Table of Supreme Court Decisions Overruled by Subsequent Decisions](https://constitution.congress.gov/resources/decisions-overruled/) from a browser. Use **Save Page As → HTML only**, so the saved page is one file. Place it at `corpus/captures/treatment-YYYY-MM-DD.html` in the release checkout on the box, with today's UTC date in the name; create `corpus/captures/` if needed. That directory is not committed.

Then run:

```bash
gideon corpus cut
```

Every full cut takes the newest dated capture. A quarterly cut after a new case-law dump needs a capture dated at or after that dump's snapshot date: save a new page today before running the cut. The cut commits the saved page beside the lockfile as `<label>/treatment.decisions-overruled.html`; that committed copy is what a receiving office installs from. The page's address is provenance and is not fetched by the command.

**Selecting a line and its courts**

`gideon corpus cut` extends the unnamed default line. Over an empty directory it makes the first cut on the source definitions' first courts. A named line starts with:

```bash
gideon corpus cut --line <name> --courts <ids>
```

`--line` names the lockfile line this cut extends. The name is lowercase words and digits joined by single hyphens; omit the flag for the default line, since `default` is reserved.

`--courts` names the line's case-law courts as a comma-separated set and requires `--line`. A named line's first cut needs `--courts`, is never `unchanged`, and has reason `tranche`. Later cuts may use `gideon corpus cut --line <name>` alone to carry that line's courts, or repeat `--courts` to choose a new set. The command never accepts `--line` or `--courts` with `--base` or `--add-courts`.

The line's newest lockfile supplies the courts, unchanged check, and reason. For pins, the cut carries from that lockfile, or from the default line's newest when the named line has no lockfile yet. The capture-date checks, verification against a prior sidecar, and same-snapshot index documents and mirror URL use that carried lockfile.

A first named cut over the same snapshots keeps the default line's companions and treatment pin while choosing its own courts. Every full cut still reads the newest dated capture and refuses one older than the case-law snapshot. The lockfile writes `line:` for a named line; omission means the default line.

Commit the new lockfile and companion files in `corpus/lockfiles/`. A release ships a named line once a hardware profile's `corpus_line` names it; a reference profile without the key continues to use the default line even when another line has a newer file. Every committed line must have a profile and every profile's line a committed lockfile. Labels share one namespace across lines, so two cuts on one UTC date meet the same used-label refusal. The record stage reads the label written by this cut, or the existing label on this line when unchanged, regardless of newer files on other lines.

The command's refusals and their fixes follow. A refusal's “run again” means repeat the command as typed, flags included:

- **Another cut is running**: wait for it to finish, then run the command again.
- **`--line` or `--courts` is given beside the derived flags**: run `gideon corpus cut --line <name> --courts <ids>`, or `gideon corpus cut --base <label> --add-courts <ids>`.
- **`--courts` is given without `--line`**: run `gideon corpus cut --line <name> --courts <ids>`.
- **The line name is malformed or is `default`**: use lowercase words and digits joined by single hyphens; omit `--line` for the default line.
- **A named line has no lockfile and no courts were supplied**: make its first cut with `gideon corpus cut --line <name> --courts <ids>`.
- **An ID is empty, repeated, or unknown**: correct the comma-separated list using `courts.yaml`; an unknown ID's refusal names the nearest ID. Run the command again.
- **A source's host is outside the corpus allowlist**: add the host to the `corpus` group in `config/egress.yaml` in a release, then run the command again.
- **A file disagrees with its fetch record or with its pinned sidecar**: remove the named file and its `.fetch.json` record from the snapshot directory, then run the command again: fetched sources are fetched anew, and captured files are reseeded from the saved page.
- **The label already has a lockfile, or is already recorded**: a label is used once. Run the command on a later UTC date; do not delete a lockfile or its record.
- **A committed lockfile does not load**: restore the named files from the release checkout, then run the command again.
- **No treatment capture is present**: save the page in the checkout as the capture step above describes, then repeat the same cut command, flags included.
- **The capture is older than the case-law snapshot**: save a new page today, dated at or after the snapshot date the refusal names, then repeat the same cut command, flags included.
- **The capture is dated before the carried lockfile's pin, after today, or has different bytes under a date already pinned**: save the page under today's UTC date as the capture step describes, then repeat the same cut command, flags included.
- **The snapshot directory holds other bytes under the capture's date**: save the page under a new date as the capture step describes, then repeat the same cut command, flags included. Keep the existing snapshot fixed.

Stopping the command with Ctrl-C is safe. Downloads already started continue in the worker, and the same command joins them. For adding courts without acquiring another snapshot, follow `docs/runbooks/release-files.md §11`.

After every cut and `models pull` on the maintaining office's build box, run `gideon archive push`. Both commands name it as their next step when they write or fetch new files, and `gideon-archive-push.timer` runs it weekly.

The push sends every committed lockfile's sidecar-listed snapshot files, the whole `corpus/lockfiles/` directory, and every pinned model revision whose hub-cache snapshot the box holds, candidates and unserved models included. It excludes `.fetch.json` records and resolve work, follows model symlinks, compares each present file with Box's SHA1 without downloading, and checks that a locally missing pinned file stands in the archive at its recorded size. An absent model revision is named and waits for a pull.

The remote layout is `corpus/snapshots/<directory>/`, `corpus/lockfiles/`, and `models/<org>/<name>/<revision>/`. One record row keeps the ids, counts, bytes, and duration.

A derived or pipeline cut adds its lockfile and companion directory, which the push sends like any other. A receiving office's derived cut (§11) keeps its lockfile in its own release and sends nothing, because the archive is the maintaining office's. Every office installs from upstream at the pin. If an upstream disappears, the maintaining office republishes under its organisation and repins in a patch release. The archive is insurance and not an install source. The product does not split files. The tenant's current per-file limit is 500 GB, above every pinned file; a larger file fails with Box's refusal and must be reported to the maintainer.

The archive is the maintaining office's folder on its Box tenant, with its location kept in the records of the office's computer systems administrators (CSAs) and in no release file. One office account repurposed for the archive has **Viewer Uploader** on that folder alone.

Its one rclone remote has `type = box`, the folder's `root_folder_id`, and the account's OAuth `token`, held in `/etc/gideon/archive-remote.conf`, root-owned with mode **0600**. Rclone alone reads and refreshes this file on every run.

The file is outside the secrets directory and every backup set made from this release on. A restore of such a set from an older release's checkout removes the live file on the build box, and the re-authorisation below puts it back. Keep no second token copy in a home directory, checkout, or transcript. Follow the re-authorisation steps below on a rebuilt box, after 60 days without token use, after revocation of the account's grant, or when the `Archive push failed` page names an OAuth refusal:

1. Restore the account's Viewer Uploader grant on the archive folder if it was revoked. On a seat with a browser, run `rclone authorize "box"` and sign in as the archive account.
2. As root, paste the printed token into the configuration file's `token` line. On a rebuilt box, recreate its single remote with `type = box` and the `root_folder_id` from the CSAs' records. Keep the file root-owned and mode 0600; do not paste the token into a command line or transcript.
3. Run `gideon archive push` by hand. The successful push clears the unit's failed state.

`gideon corpus install <label>` takes a committed lockfile on the selected profile's line onto a box. A label on another line is refused before fetching, and the refusal names two fixes: the profile line's newest label, or a change to `hardware_profile` in `/etc/gideon/site.yaml` that selects the other line.

Before fetching, the install checks that the worker, search store, vector store, and embedding server are declared, running, and healthy. It also checks that the site's selected profile in `models.lock` supplies an embed pin and embedding space. The `preconditions` row names that space.

The install fetches each fetched source's pinned files that the box does not already hold whole, from `mirror_url` where the lockfile sets one. A captured source is copied from the checkout's committed companion into its snapshot directory, with no fetch deferred. Every file's digest and size are checked against the sidecar, and the label is recorded as `installing`.

On the box that cut the lockfile, the whole copies are kept. A receiving office gets fetched sources from upstream and captured pages from the release.

The install keeps each snapshot directory a recorded lockfile still needs, whether that lockfile is cut, installing, or installed, or was the previously installed one. It removes a directory only older superseded lockfiles pin. It holds the same corpus lock as the cut and the watch.

After the worker's stages, the install calls the build. It clusters the installed record's near-duplicate chunks and builds both halves of an index generation. Every chunk carries its cluster and boilerplate flag, and the search index and vector collection are named for the lockfile and the embedding space. The build then materializes each cited case's risk state for the generation and writes its build report to the record. The report holds each court's documents by status, precedential status, and text source, its page-anchor coverage and agreement figure, and the run's wall-clock.

`gideon index build caselaw` runs the same build directly, defaulting to the newest committed lockfile on the selected profile's line. An explicit `--lockfile <label>` refuses a label off that line. The command `gideon index build caselaw --sample` builds the eval sample generation on the `gideon-ci` sibling, never in production. That generation holds every gold document of the eval set plus a fill of about 1 % chosen from the lockfile's label. A build leaves its generation standing built. Serving switches to it only when `gideon index promote` runs, a separate command the build does not call.

Before the build, the install stages the case law. The worker reads the snapshot's courts, dockets, opinion clusters, citations, and opinions files, reading the opinions file once. It writes each lockfile court's rows, unchanged and under each file's header, to `/data/work/<label>/caselaw/<court>/`. A `stage.json` record beside them names the inputs and the counts.

One line per court gives its counts. The install writes each court's counts to the record once, so a build report gathered after `clean` still reads them. The source's line ends `counts recorded`, or `counts already recorded` on a repeat.

Staging takes about two and a half hours for tranche 1. The ingest that follows, one worker job per court making each staged opinion a document, took about four hours more on the reference box. The `collections` stage's build of tranche 1 took about three hours there when nine in ten of its vectors were copied from the embedding ledger, and a build that embeds them all derives at about nine hours. While the label is still installing, running the command again finds the record whole and prints `complete; nothing deferred; counts already recorded`. Stopping it with Ctrl-C is safe because the stage continues in the worker and the same command joins it. `/data/work` is derived state outside every backup set.

After the ingest, the install measures how far GIDEON's citation edges agree with CourtListener's citation map, one worker job per court. The first job stages the snapshot's `citation-map` file once for the label. It writes each lockfile court's rows, unchanged and under the file's header, to `/data/work/<label>/caselaw/citation-map/<court>.csv` with a `map.json` record beside them. The other courts' jobs wait for it.

Each job writes its figure to `/data/work/<label>/caselaw/<court>.agreement.json`. One line per court gives the `ready` documents measured, the pairs GIDEON found and the pairs the map found, the map's rows citing an opinion outside the label's courts, and the agreed pairs as a share of each side. It also gives the map-only pairs split into those GIDEON saw but left unresolved and those it missed.

The figure is reported and never refuses the install. On a bounded run of 2,000 opinions per court, the map's pass took about two minutes and each court's job about four and a half. Over the whole of tranche 1, the stage took about two and a half minutes. A repeat run while the label is still installing finds the map whole and writes the figures again.

After agreement, `collections` prints a verdict for each collection: `unchanged` for the same inputs in a built or live generation, `needs build` for absent inputs or a building or failed generation. Each row names the generation and inputs hash. A summary says how many need a build.

The `generation` row records each one as created or found. A found generation keeps its name and gains this label in its lockfiles. An unchanged collection defers no build job.

A built generation with no report or a newest report naming a failed stage or lacking treatment data still says `unchanged`, adding `its treatment and report to finish`. The summary counts it separately as `to finish`.

A built generation whose newest report lacks a staged count the record holds is finished the same way, adding `its report to re-gather`. This is how `gideon corpus install <label>` recovers an installed label's staged figures. A label installed before the counts were recorded keeps them null. Finishing runs only treatment then report, never rebuilding or deferring clustering, lexical, or dense jobs, and keeps the generation and its build timestamps. A live generation is never finished.

For each collection needing a build, the rows follow the build's stages. `cluster` waits for the near-duplicate clustering. `build` waits for the lexical job. `counts` reports its documents, chunks, bytes, and timestamp. `dense` waits for the embedding job with progress figures. `built` reports the vectors, counts, timestamp, and state. `treatment` replaces the generation's risk states whole and prints the switches and distribution counts using the lockfile's treatment capture when pinned. `report` writes the build report to the record, including the treatment distribution when available, and a failed stage also writes a report. The search index and vector collection carry the generation's name.

Once every collection's generation is built or live and any required treatment and report finishing succeeds, `installed` moves the label from installing to installed with its timestamp. In that same transaction, only earlier labels standing installing or installed become superseded, with their timestamps kept. Later labels are left for their own installs. The row names the superseded labels.

`clean` removes `/data/work/<label>/` whole, then `retain` keeps or removes snapshots by the rule above. The work directory is outside every backup set. The snapshots and the record remain.

A repeat install still fetches any missing pinned files and verifies every file. A label already installed skips `stage`, `ingest`, `overruled`, and `agreement`, each row saying `is installed; nothing to do`. Its installed timestamp is kept. Collection verdicts still run, and `clean` runs on every install, reporting an absent directory when there is nothing to remove.

If interrupted during a build, the job continues in the worker and the same command rejoins it. If interrupted during treatment, the next run replaces the generation's states whole. If interrupted after the installed transaction or during cleanup, the repeat run skips the worker stages and finishes removing the directory.

After `retain`, when any generation stands built, the install prints that a built generation serves nothing until it is promoted, then `Next: gideon index promote <gen_id>` for each built generation in the rows' order. A live generation gets no Next line. The install does not call promote.

The install's refusals and their fixes:

- **Another corpus command is running**: wait for it to finish, then run the command again.
- **A build service is absent, stopped, or unhealthy**: Run `gideon logs <service>` with the name in the refusal. Restore the service with `gideon apply`, then run `gideon corpus install <label>` again.
- **The site or model lock is invalid, the profile unknown, or its embed pin or space missing**: restore the matching release files and correct the site's profile as the refusal directs, then run `gideon corpus install <label>` again.
- **The label is on another line**: install the newest committed label on the selected profile's line, as the refusal names, or select a profile on the label's line with `hardware_profile` in `/etc/gideon/site.yaml`. An explicit `index build --lockfile <label>` has the same refusal.
- **The lockfile's pipeline is not registered in this release**: make a new cut on the profile's line, then install that label.
- **A file on disk is short or disagrees with its sidecar line**: the copy is damaged. Remove the named file and its `.fetch.json` record, then run the command again: fetched sources come from upstream and captured files from the committed copy.
- **A file just fetched disagrees with its sidecar line**: the upstream now serves other bytes under the pinned name. Repin as the directory's README says, with a `mirror_url` serving the pinned bytes or a new cut. Then remove the named file and its record, and run the command again.
- **The label is superseded**: install the newest committed label on the profile's line that the refusal names.
- **The lockfile's base is not recorded on this box**: a derived lockfile follows its base. Run `gideon corpus install <base>` first, then re-run `gideon corpus install <label>`.
- **A lockfile court is absent from the dump's courts file**: the court map names a court the snapshot lacks. Review `courts.yaml`, then make a new cut.
- **A stage input is missing or its digest is off the pin**: remove the named snapshot file and its `.fetch.json` record, then run the command again, which fetches and verifies it before staging.
- **The stage record disagrees with the lockfile**: remove the named work directory, then run the command again.
- **A court's stage counts differ from the recorded ones**: a label's counts are recorded once. Make a new lockfile with `gideon corpus cut` and install it; nothing is deleted.
- **The worker cannot write the work directory**: run `gideon host provision`, then `gideon apply`, then re-run `gideon corpus install <label>`.
- **The lockfile pins no `citation-map` file**: the label was cut before the map was pinned. Run `gideon corpus cut` to pin it, then run `gideon corpus install <new label>`.
- **The agreement's `citation-map` input is missing or off the pin**: remove the named snapshot file and its `.fetch.json` record, then run the command again, which fetches and verifies it.
- **An agreement job fails as `invalid` or `malformed`**: the staged map directory disagrees with the stage, or a staged file or the map's record is damaged. Run `gideon logs gideon-worker` to inspect the failure. Removing `/data/work/<label>/caselaw/citation-map/` lets the next run stage the map again.
- **The matching generation is retired**: make a new lockfile with `gideon corpus cut` and install it. It is never rebuilt in place. To retire an unwanted building, built, or failed generation, run `gideon index retire <generation>`. The next `gideon index gc` drops a never-promoted generation's stores immediately; a previously promoted one keeps its retirement hold. The record stays retired.
- **A lexical or dense build fails**: Follow the refusal's fix and use `gideon logs <name>` with the worker or store it names. Then run `gideon corpus install <label>` again to resume. The label remains installing.
- **A generation is missing or not built or live at the installed move**: run `gideon corpus install <label>` again; the label stays installing until all its generations finish.
- **The installed move finds the label missing or still cut**: run `gideon corpus install <label>` again to record it before the move. A superseded label requires the newest committed label of the profile's line instead.
- **The work root cannot be listed or the label's directory removed**: restore access to the path the refusal names, then run `gideon corpus install <label>` again. The installed move is kept and cleanup runs again.

## 11. Adding courts: the derived cut

A receiving office uses a derived cut to add its state's courts when the newest committed lockfile on its selected profile's line does not cover them. The maintaining office uses the same command for its own later tranches. Run it on the box from the release checkout, using an earlier committed lockfile on that line as the base. The base must also have been cut or installed on this box.

Find candidate court IDs in `courts.yaml` by state code and by the `state_supreme` and `state_appellate` levels. For Tennessee, run this from the checkout; replace `TN` for another state:

```bash
grep -E 'state: TN, level: state_(supreme|appellate)' courts.yaml
```

The Tennessee entries are `tenn` (supreme) and `tenncrimapp`, `tennctapp`, and `tennsuperct` (appellate). CourtListener's table also carries courts long gone, such as `tennsuperct`, a nineteenth-century court; the office decides which of its state's courts belong in this cut. Use the ID before each colon, separated by commas, with no state shorthand.

From the checkout, run:

```bash
gideon corpus cut --base <label> --add-courts <ids>
```

With `gideon` on the path, the same command is:

```bash
gideon corpus cut --base <label> --add-courts <ids>
```

For example, `--add-courts tenn,tenncrimapp,tennctapp` names three Tennessee courts. The command extends the base's `courts[]`, sorts the IDs, and writes a new `corpus-YYYY-MM-DD.yaml` with `base: <label>` and `reason: tranche`, inheriting the base's line. The default line stays unnamed, and a named line retains its `line:` field; `--line` is refused beside the derived flags.

The command copies the base's source pins, sidecars, and index documents byte for byte into the new lockfile and its companion directory, then records the new cut. It downloads nothing and does not ask the worker to fetch or verify files. The base stays fixed.

Commit the new lockfile and companion files in the office's own release, then run `gideon corpus install <new label>` from that release. On a box that has not recorded the base, `gideon corpus install <base>` comes first: the install refuses with that fix before it fetches anything.

If the command refuses:

- **Only one flag was supplied**: give both `--base <label>` and `--add-courts <ids>` in the same `corpus cut` command.
- **The base label is malformed or unknown**: choose a committed `corpus-YYYY-MM-DD` label on the profile's line under `corpus/lockfiles/`, then run the command again.
- **The base lacks a source that lockfiles from its joined date carry**: run a full cut on the base's line first, adding `--line <name>` when named and following the capture step in `docs/runbooks/release-files.md` §10, then derive from its new label.
- **An ID is empty, repeated, or unknown**: correct the comma-separated list using `courts.yaml`; an unknown ID's refusal names the nearest ID. Run the command again.
- **An ID is already in the base**: choose an ID absent from that base's `courts[]`, then run the command again.
- **The base is not recorded on this box**: run `gideon corpus install <base label>`, then re-run `gideon corpus cut --base <base label> --add-courts <ids>`. If its record disagrees with its lockfile, restore the matching lockfile from the release checkout first.
- **Today's label already has a lockfile or record**: run the cut on a later UTC date. A label is used once; do not delete its files or record.
- **A newer lockfile on the base's line already pins the requested state**: the command names it as `unchanged` and writes no files. Use that label; the record stage records it if needed.
- **A committed base is missing, dated after its derived lockfile, or on another line**: restore the lockfiles and companions from the release checkout, then run the command again.

Ctrl-C is safe: the lock is released, and a repeat run records a lockfile written before the interruption without rewriting it.

After a total-loss recovery by `docs/runbooks/backup-restore.md §5`, the corpus record returns with the restored set. If the release's newest committed lockfile on the selected profile's line already carries the office's courts, install that lockfile with `corpus install <label>`. If the release lacks the office's derived lockfile, run this cut again from the same committed base with the same IDs on a later UTC date; it writes the same pins and courts under a new label.

## 12. `config/release-signers`

This allowed-signers file contains the public keys trusted to sign release tags. It ships with the release and its public export; it is not an office setting. `upgrade` runs `git verify-tag` as the checkout's owner against the installed tree's copy, never the fetched tag's copy, before checking anything out. A lightweight, unsigned, foreign-key, or unverifiable tag refuses. Every tag on the public repository, `v0.2.0` and `v0.3.0` included, is an annotated tag signed with a release key and verified against this file when it was signed. After a key rotation removes that key's line, a tag it signed no longer verifies against a later copy of this file. The public history begins at `v0.2.0`.

The release maintainer changes this file at a key rotation. Add the new key's line in a release signed by the old key. Sign the next release with the new key and remove the old line one release later. The release note names the rotation. This overlap lets a server one release behind verify the next tag. An office whose installed release does not yet trust the new key upgrades first to the release that adds it. In the release that starts signing with the new key, update the fingerprint printed in `README.md` step 1 and `docs/runbooks/install-upgrade.md §1`. The check in `tests/test_install_sequence.py` fails if a printed fingerprint matches none of the keys in `config/release-signers`.

At the image handover, TNMD's CSA reads the fingerprint from the key's entry in the password manager or runs `ssh-keygen -lf <public-key-file>` over the public part of the key on TNMD's primary server. The CSA reads the fingerprint aloud or sends it in a message outside the repository so the receiving office can verify its clone independently.

### A compromised release key

When a release key is lost or stolen, TNMD replaces it without the overlap used for a planned rotation. A stolen key could sign the overlap release, so each office confirms the new key's fingerprint directly with TNMD before it changes which releases it trusts.

#### What TNMD does

1. **Send the hold notice immediately.** As soon as TNMD learns the key is lost or stolen, use the contacts kept outside the repository to tell every office that received an image handover to hold all upgrades until a second notice. The notice gives the earliest time the key may have been misused. The installed signers files still trust the old key, so send this notice before generating a replacement or preparing a release.
2. Replace the key on TNMD's primary server and replace its copy in the password manager.
3. In one release commit, replace the old key's line in `config/release-signers` and update both printed fingerprints. The release note explains the change and says that earlier tags no longer verify against the new signers file. On TNMD's own `/opt/gideon`, take the signers file from that prepared release commit. Confirm the new line's fingerprint against the replacement key and make the trust commit described below, with the file taken from the release commit before its tag has been signed.
4. From TNMD's install home, run the release-signing command for the prepared version with the new key. The command reads the home's installed signers file to decide which key it trusts, so the trust commit precedes signing. TNMD can then upgrade to the signed release.
5. **Send the second notice after publishing the release.** Give each office the new tag and tell them to call TNMD to have its CSA read the fingerprint.

#### What each office does

Start from the clean installed checkout. Run the commands below from `/opt/gideon` as the checkout's owner.

1. From the hold notice, suspend all upgrades. A tag signed with the stolen key still passes the signature check while the installed signers file trusts that key.
2. After the second notice, call TNMD using a contact your office already has on record. Use that contact even if the notice supplies a different one. Tell TNMD's CSA which release the server runs and when it was installed or last upgraded, then ask them to read the new fingerprint. If either happened at or after the earliest time the hold notice gave, or the date is unknown, stop here: the installed release may be one the stolen key signed, and this procedure would run its code as root. TNMD then arranges the reinstall of a release it confirms.
3. Before changing any files, check that HEAD is detached. At this point HEAD is still at the installed commit.

   ```bash
   git symbolic-ref -q HEAD
   ```

   A detached HEAD prints nothing. If the command prints a branch, such as `refs/heads/<branch>`, stop with the checkout still clean and tell TNMD. The trust commit would advance that branch.

4. Fetch the tags.

   ```bash
   git fetch --tags --force origin
   ```

   Once the fetch succeeds, take the new release's signers file. Use the tag from the second notice for `<tag>` throughout.

   ```bash
   git restore --source=refs/tags/<tag> -- config/release-signers
   ```

   Once the file is in place, verify the new tag against it and read the name signed inside it.

   ```bash
   git -c gpg.ssh.allowedSignersFile=config/release-signers verify-tag refs/tags/<tag>
   git for-each-ref --format='%(tag)' refs/tags/<tag>
   ```

   Take the fingerprint only if the command succeeds and prints `Good "git" signature for gideon-release with ED25519 key SHA256:<fingerprint>`. Compare that fingerprint with the one TNMD's CSA read on the call. The `for-each-ref` command prints the name signed inside the tag, which must be the tag the second notice gave. A key absent from the signers file can also produce `Good "git" signature with ED25519 key SHA256:<other>`, followed by `No principal matched.` and a failing exit status.

   If verification fails, the line naming `gideon-release` is missing, or the fingerprints or the signed tag name differ, restore the original file. This returns the checkout to its prior clean state. Stop and tell TNMD.

   ```bash
   git restore config/release-signers
   ```

   After successful verification and a matching fingerprint, check the tracked changes before committing.

   ```bash
   git status --porcelain --untracked-files=no
   ```

   The check prints ` M config/release-signers`. With that tracked change still present, `upgrade` refuses at `preconditions`.

5. Commit the signers file as the trust commit. Replace `<name>` and `<address>` with your name and email address. The flags supply the identity for this commit even when the account has no Git identity configured.

   ```bash
   git -c user.name="<name>" -c user.email="<address>" commit -m "Trust the new release key" -- config/release-signers
   ```

6. Put a local branch named with today's date on the trust commit so the commit stays reachable for rollback. Creating the branch leaves HEAD detached. If you repeat the HEAD check from step 3, it still prints nothing. Fetching tags leaves this branch in place.

   ```bash
   git branch trust-<YYYY-MM-DD>
   ```

7. Run the upgrade. If it stops before the `checkout` row, follow the failing row's fix and re-run the upgrade. Do not answer such a stop with a rollback.

   ```bash
   gideon upgrade <tag>
   ```

#### What `upgrade` refuses meanwhile

| State | Upgrade check |
|---|---|
| The installed signers file still carries the old key. | The new tag refuses at `signature` because the checkout does not trust the new key. |
| The signers file has been replaced and the change is still uncommitted. | `preconditions` refuses the dirty checkout. |
| The office has made the trust commit. | The new tag passes `signature`, and tags signed with the old key refuse there. |
| A tag signed with the stolen key arrives before the trust commit. | The tag can still pass `signature` against the old signers file, which is why the hold notice suspends upgrades. |

#### Rollback

The trust commit becomes a rollback target when the forward upgrade's `backup` row creates `pre-<tag>`. The set's manifest records the commit the checkout is leaving. Without a tag argument, rollback selects the newest complete pre-upgrade set. After a run that stopped at `signature` or `preflight`, that set can belong to an earlier release and restore a checkout that still trusts the stolen key.

Use the failing row's fix and `docs/runbooks/install-upgrade.md §2` to decide whether to roll back. A held engine lock at `apply` or `engine-verify` calls for waiting and retrying. A red `worker-verify` calls for reading the worker's logs and running worker verification by hand, with the rollback, given the new release's tag, only when that hand run fails again. When the model declines on every attempt at `engine-verify`, the fix calls for running engine verification by hand. If the fix calls for rollback, give the new release's tag. This selects that release's pre-upgrade set alone and refuses if the set is absent.

```bash
gideon upgrade --rollback <tag>
```

### Restoring the signers file

If `upgrade` names a missing or damaged signers file, restore `config/release-signers` as the checkout's owner from the current checkout's commit with `git restore --source=HEAD --staged --worktree -- config/release-signers` in `/opt/gideon`, then retry the upgrade. That commit may be the installed release or the trust commit before an upgrade or after a rollback. Follow `docs/runbooks/install-upgrade.md §2` when the tag itself does not verify. Take the signers file from a tag that failed verification only during the compromised-key procedure above, after TNMD's CSA reads the new fingerprint on your call. Add a signing key only through a release or through the trust commit after confirming its fingerprint.
