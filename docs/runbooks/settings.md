# Office settings

This page lists the settings for this release. GIDEON generates it from the release. Do not edit it by hand.

## 1. Policies an office may adjust

### Networks with web access only

`https_only_cidrs` — These IPv4 ranges grant HTTPS access to the web interface. A separate rule can still grant SSH access to the same address.

Adding a range lets every computer on it reach the sign-in page. Leaving the list empty limits web access to the office networks.

Default: `[]`.

No dashboard shows this value; at most one shows how many are set.

After editing, run these commands in order:

1. `gideon host provision --only firewall`
2. `gideon apply`

### Networks with SSH access only

`ssh_only_cidrs` — These IPv4 ranges let administrators connect over SSH under the server's login limits. Web access requires a separate rule.

Each added range exposes the SSH service to more computers. Removing a range can cut off administrators who connect through it.

Default: `[]`.

No dashboard shows this value; at most one shows how many are set.

After editing, run these commands in order:

1. `gideon host provision --only firewall`
2. `gideon apply`

### Sign-in session length

`auth.session_hours` — This sets how many hours a web session lasts.

Short sessions require more frequent sign-ins. Long sessions give someone with a stolen session token more time to use it.

Default: `12`.

After editing, run these commands in order:

1. `gideon apply`

### Local backup retention

`backup.local_days` — The server keeps nightly files locally for this many days. It also keeps enough database backups to restore to a point in time at least that far back.

A longer window takes more disk space. A shorter one gives staff less time to discover a problem before older backups expire.

Default: `7`.

After editing, run these commands in order:

1. `gideon apply`

### Remote backup retention

`backup.remote_days` — This sets how long dated backups stay in the writable directory on the backup server.

Longer retention uses more storage. Read-only snapshots may still contain backups after the server removes them from the directory.

Default: `30`.

After editing, run these commands in order:

1. `gideon apply`

### Restore test frequency

`backup.drill_interval` — This sets how often the server schedules a test restore on a Saturday at 04:00 office time.

More frequent tests use server resources more often. Longer intervals can delay discovery of a backup that cannot be restored.

Default: `1m`.

Allowed values: `1w`, `2w`, `1m`, `3m`, `6m`, `1y`.

After editing, run these commands in order:

1. `gideon apply`

### Web search

`web.search` — Turning this on makes web search available in General chat. Turning it off stops the search service.

Searches can send text from a chat to internet search engines. Turning search off prevents users from looking up current web information through chat.

Default: `on`.

Allowed values: `on`, `off`.

After editing, run these commands in order:

1. `gideon apply`

### Web search providers

`web.engines` — These are the search engines the server can query when web search is on.

Adding providers can widen the search and send the query to more companies. Providers that block automated requests may return no results.

Default: `[bing, wikipedia, mojeek]`.

Allowed values: `duckduckgo`, `brave`, `bing`, `startpage`, `wikipedia`, `google`, `mojeek`.

After editing, run these commands in order:

1. `gideon apply`

### Web result domains

`web.domain_filter` — This list limits search results to the named domains and their subdomains. Enter lowercase domain names. An empty list allows any domain.

A short list can exclude useful sources. The search providers still receive the query even when the filter excludes all their results.

Default: `[]`.

After editing, run these commands in order:

1. `gideon apply`

### Chat and upload retention

`retention.chats` — Each night the server deletes chats that have been idle for longer than this interval, along with their uploads. This includes pinned and archived chats.

Longer retention gives users more time to return to their work and leaves sensitive material on the server longer.

Default: `90d`.

Allowed values: `1d`, `7d`, `30d`, `60d`, `90d`, `180d`, `1y`.

After editing, run these commands in order:

1. `gideon apply`

### Rated answers kept for review

`retention.kept_turns` — This sets how long the server saves rated Legal questions and answers for review after the last update to the rating. Enabling it displays a notice to users.

A longer interval gives staff more time to review answers and keeps sensitive questions on file longer. Turning this off removes review copies at the next nightly cleanup.

Default: `off`.

Allowed values: `off`, `60d`, `90d`, `180d`, `1y`.

After editing, run these commands in order:

1. `gideon apply`

## 2. Facts about the office

### Full office name

`office.name` — The instructions for General and Legal chats use the office's full name.

A wrong name can make the instructions appear to come from another office.

Default: required, no default.

After editing, run these commands in order:

1. `gideon apply`

### Office abbreviation

`office.short_name` — The dashboard title and alert emails identify the office by this short name.

Offices that share an abbreviation can have trouble telling their alerts apart.

Default: required, no default.

After editing, run these commands in order:

1. `gideon apply`

### Office time zone

`office.timezone` — The server uses this IANA time zone for its clock, containers and scheduled tasks.

The wrong zone can move backups and maintenance into working hours.

Default: required, no default.

The timezone step can change the server's time zone only if the current zone is `UTC` or `Etc/UTC`. It refuses to replace any other zone. To change it by hand, follow docs/runbooks/install-upgrade.md §10.

After editing, run these commands in order:

1. `gideon host provision --only timezone`
2. `gideon apply`

### Server name

`hostname` — This DNS name is the web address users open over HTTPS. The server also uses it in links to the dashboard.

Users may be unable to connect securely if DNS points elsewhere or the certificate omits the name.

Default: required, no default.

No dashboard shows this value; at most one shows how many are set.

After editing, run these commands in order:

1. `gideon apply`

### Alternative web address

`https_address` — Users can also open the site over HTTPS at this IPv4 address on the server if a VPN interferes with access by name.

The server's certificate must also cover this address, and the server's checks refuse the setting until it does.

Default: `""`.

No dashboard shows this value; at most one shows how many are set.

After editing, run these commands in order:

1. `gideon apply`

### Office networks

`lan_cidrs` — Computers in these IPv4 ranges can reach the web interface over HTTPS and connect to the server over SSH.

An overly broad range exposes both services to more computers. Leaving out an administrator's network can cut off remote access.

Default: required, no default.

No dashboard shows this value; at most one shows how many are set.

After editing, run these commands in order:

1. `gideon host provision --only firewall`
2. `gideon apply`

### Federal appeals court

`jurisdiction.circuit` — Enter the CourtListener ID of the office's federal circuit. The server gives its decisions priority in legal research.

The wrong circuit can give priority to decisions from outside the office's jurisdiction.

Default: required, no default.

After editing, run these commands in order:

1. `gideon apply`

### Federal district courts

`jurisdiction.districts` — These CourtListener IDs identify the districts used to rank and label court decisions.

Omitting a district can lower the priority of its decisions. Adding a district here does not download its opinions.

Default: required, no default.

After editing, run these commands in order:

1. `gideon apply`

### State courts

`jurisdiction.states` — Enter the CourtListener ID of each home state's highest court. The server uses `courts.yaml` to include that state's appellate courts in the ranking.

A wrong state gives its courts priority in research. The installation checks warn if the collection lacks appellate decisions from a listed state.

Default: required, no default.

After editing, run these commands in order:

1. `gideon apply`

### Active Directory domain

`auth.ldap.host` — The server uses this domain name to reach the office's domain controllers for directory sign-in and time synchronization.

Naming a single controller can leave both services dependent on that computer.

Default: required, no default.

No dashboard shows this value; at most one shows how many are set.

After editing, run these commands in order:

1. `gideon host provision --only time-sync`
2. `gideon apply`

### Directory service port

`auth.ldap.port` — The server connects to Active Directory on this TCP port using LDAP over TLS.

A closed port or a service that cannot negotiate TLS prevents directory sign-in.

Default: `636`.

After editing, run these commands in order:

1. `gideon apply`

### Directory search starting point

`auth.ldap.search_base` — This distinguished name identifies the part of Active Directory to search for accounts.

A narrow search can miss authorized users. A wider search includes more directory entries.

Default: derived from `auth.ldap.host`.

No dashboard shows this value; at most one shows how many are set.

After editing, run these commands in order:

1. `gideon apply`

### Directory lookup account

`auth.ldap.bind_user` — The server uses this service account to look up users and groups in Active Directory.

The account needs permission to read group memberships. Extra privileges increase the damage a compromised account could cause.

Default: `svc-gideon-ldap`.

No dashboard shows this value; at most one shows how many are set.

After editing, run these commands in order:

1. `gideon apply`

### Sign-in group

`auth.ldap.users_group` — Direct members of this Active Directory group may sign in. Use the full distinguished name for a group outside the default Users container.

A broad group admits more users. Membership through a nested group alone does not grant access.

Default: `GIDEON-Users`.

No dashboard shows this value; at most one shows how many are set.

After editing, run these commands in order:

1. `gideon apply`

### Administrators group

`auth.ldap.admins_group` — Users who have signed in once and belong directly to both this group and the sign-in group get the administrator role at the nightly 03:00 user check, which can also be run at once (docs/runbooks/office-services-setup.md §1). Its direct members also get the Admin role in the monitoring dashboard when they next sign in to it.

A mistaken membership can give someone access to other users' chats and administration of the monitoring dashboard.

Default: `GIDEON-Admins`.

No dashboard shows this value; at most one shows how many are set.

After editing, run these commands in order:

1. `gideon apply`

### Groups available for sharing

`auth.ldap.mirror_groups` — The server copies direct memberships from these directory groups so users can select them when sharing.

A group with more members than expected can expose shared material to unintended readers. These groups alone do not grant sign-in access.

Default: `[]`.

No dashboard shows this value; at most one shows how many are set.

After editing, run these commands in order:

1. `gideon apply`

### Backup server

`backup.target.host` — This is the SSH host that receives dated backups through rsync.

An unreachable host prevents the office from sending new backups off the server.

Default: required, no default.

No dashboard shows this value; at most one shows how many are set.

Before the edit, prepare the backup account, the server's backup key, and a writable directory on the new target, as docs/runbooks/office-services-setup.md §3 describes. The preflight run below reports the result in its `backup-ssh` row.

After editing, run these commands in order:

1. `gideon preflight`
2. `gideon apply`

### Backup directory

`backup.target.path` — The backup server stores dated snapshots under this directory on one filesystem.

A directory on the wrong volume can run out of space or fall outside the storage system's snapshot schedule.

Default: required, no default.

Before the edit, prepare the backup account, the server's backup key, and a writable directory on the new target, as docs/runbooks/office-services-setup.md §3 describes. The preflight run below reports the result in its `backup-ssh` row.

After editing, run these commands in order:

1. `gideon preflight`
2. `gideon apply`

### Backup account

`backup.target.user` — The server signs in over SSH as this account to transfer backups and check the destination.

Insufficient permissions can stop transfers. Administrator privileges expose more of the backup server if the account is compromised.

Default: `gideon-backup`.

No dashboard shows this value; at most one shows how many are set.

Before the edit, prepare the backup account, the server's backup key, and a writable directory on the new target, as docs/runbooks/office-services-setup.md §3 describes. The preflight run below reports the result in its `backup-ssh` row.

After editing, run these commands in order:

1. `gideon preflight`
2. `gideon apply`

### Read-only backup copies

`backup.target.protected_path` — This absolute path lets the server check the backup system's own read-only copies of the backup directory.

Without the path the server cannot verify those copies. The backup system needs its own snapshot schedule.

Default: none.

Before the edit, confirm that the path holds one directory per read-only copy, as docs/runbooks/office-services-setup.md §3 describes. The preflight run below reports in its `backup-protected` row whether those copies refuse writes.

After editing, run these commands in order:

1. `gideon preflight`
2. `gideon apply`

### Outgoing mail server

`alerts.smtp.host` — The server sends alert email through this SMTP relay.

An unreachable relay can leave staff unaware of an outage.

Default: required, no default.

No dashboard shows this value; at most one shows how many are set.

After editing, run these commands in order:

1. `gideon apply`
2. `gideon alerts test`

### Alert sender address

`alerts.smtp.from` — This address appears in the From field of alert emails.

The relay or a recipient's spam filter may reject mail from an unapproved address.

Default: required, no default.

No dashboard shows this value; at most one shows how many are set.

After editing, run these commands in order:

1. `gideon apply`
2. `gideon alerts test`

### Mail relay account

`alerts.smtp.user` — For a relay that requires sign-in, supply this account and its password separately. The relay must offer STARTTLS to protect the password.

Leaving the name empty requires a relay that accepts mail from the server without authentication. Supplying a password alone fails the installation checks.

Default: `""`.

No dashboard shows this value; at most one shows how many are set.

After editing, run these commands in order:

1. `gideon apply`
2. `gideon alerts test`

### Mail relay port

`alerts.smtp.port` — The server connects to the SMTP relay on this TCP port.

A port blocked by the firewall or reserved for a different mail protocol prevents alert delivery.

Default: `25`.

After editing, run these commands in order:

1. `gideon apply`
2. `gideon alerts test`

### Urgent alert recipients

`alerts.recipients` — These email addresses receive alerts that need immediate attention.

An outdated list can send details about the server to the wrong people or leave an outage unreported to the staff who can fix it.

Default: required, no default.

No dashboard shows this value; at most one shows how many are set.

After editing, run these commands in order:

1. `gideon apply`
2. `gideon alerts test`

### Server hardware profile

`hardware_profile` — This name selects the model configuration and hardware requirements in `models.lock`.

An unknown name stops installation. A profile that requires more disk space than the server has can fail the storage check.

Default: `2x96v-256d`.

After editing, run these commands in order:

1. `gideon preflight`
2. `gideon apply`

### Container image registry

`registry` — Docker uses this registry and repository prefix to locate the container images listed in `images.lock`.

A wrong prefix can prevent image downloads. When the docker-engine step writes this setting, it restarts Docker and every container on the server with it.

Default: `ghcr.io/tnmd-fdo`.

No dashboard shows this value; at most one shows how many are set.

For a registry on the libvirt bridge network, the docker-engine step adds an HTTP exception to Docker's list if the list is absent or empty. It refuses to add a new address to a nonempty list. Changing the address or removing the site key leaves the old exception in place. Review the list with the other administrators. See docs/runbooks/install-upgrade.md §10.

After editing, run these commands in order:

1. `gideon host provision --only docker-engine`
2. `gideon apply`

### Outbound proxy

`egress_proxy` — The server uses this proxy for outbound requests including package downloads, Docker image downloads and web searches.

An unreachable proxy can block updates and searches. When the docker-engine step writes this setting, it restarts Docker and every container on the server with it.

Default: `""`.

No dashboard shows this value; at most one shows how many are set.

The egress-proxy step updates or removes the proxy for APT. The docker-engine step sets missing proxy entries but refuses to replace a different proxy. It leaves Docker's old proxy in place when you clear the site value. Change or remove Docker's proxy entries by hand as described in docs/runbooks/install-upgrade.md §10.

After editing, run these commands in order:

1. `gideon host provision --only egress-proxy`
2. `gideon host provision --only docker-engine`
3. `gideon apply`

### Docker network address range

`docker_address_pool` — Docker allocates container networks from this IPv4 range. Leaving it empty on a new installation lets Docker choose the range.

An overlap with office networks can prevent containers from reaching the directory or mail server. When the docker-engine step writes this setting, it restarts Docker and every container on the server with it.

Default: `""`.

No dashboard shows this value; at most one shows how many are set.

The docker-engine step can set an absent or empty pool list. It refuses to replace a different pool and keeps the old pool when you clear the site value. Follow docs/runbooks/install-upgrade.md §10 to change or remove it.

After editing, run these commands in order:

1. `gideon host provision --only docker-engine`
2. `gideon apply`

## 3. Settings this release fixes

### Administrators can open users' chats

Value: yes. The nightly cleanup needs this access to read chats and delete those that expire.

### Users can export their chats

Value: yes. Export stays enabled until a release lets the office choose whether to allow it.

### Prompt logging

Value: `metadata_only`. This release has no full-text prompt log, so administrators cannot use the log to read what users typed.

## 4. Changing a setting

Edit `/etc/gideon/site.yaml` on the server. Before applying the change, run `gideon render --diff` to see which services the server will recreate. Run the commands listed under the setting in the order shown. If a command refuses the change, it prints the fix.
