# Office-services setup for GIDEON

The first five of the six sections below describe office services GIDEON depends on, and `./preflight.sh` cannot pass until those services are ready. An office's computer systems administrator (CSA) prepares them, recording each site value in `/etc/gideon/site.yaml` and placing each supplied secret as a file under `/etc/gideon/secrets/`. The last section describes optional access from staff phones.

The work comes after the first host provision run and before preflight, as described in [`docs/runbooks/install-upgrade.md`](install-upgrade.md) §1. Provision brings the box's host layer to its target state.

Each of the first five sections starts with the requirement and the preflight row that checks it, then gives the setup steps. A paragraph headed **TNMD example** shows how the office that first ran GIDEON met the requirement with its own equipment; substitute your own. No script performs these steps: the CSA does them, and preflight checks the result.

## 1. Active Directory

GIDEON needs four things from Active Directory: LDAPS to the domain in `auth.ldap.host`; a bind account that can read users, groups, and `memberOf`; the users and admins groups; and a `userPrincipalName` on every account that will sign in. The domain controllers must already serve LDAPS on port 636 (`auth.ldap.port`) with a certificate as §4 describes. Preflight's `ldap` row binds, resolves the configured groups, and checks every users-group member through `memberOf` for a UPN.

Create a read-only bind account such as `svc-gideon-ldap` in the office's service-accounts OU or the default `Users` container, and set its User logon name to a UPN such as `svc-gideon-ldap@example.org`.

In `auth.ldap.bind_user`, give the account name alone, and GIDEON binds as `<auth.ldap.bind_user>@<auth.ldap.host>`. Where the UPN's suffix differs from the domain, give the full UPN or the account's DN instead.

Generate a long random password in the office password manager first. Set **Password never expires** and **User cannot change password**, and leave **must-change-at-next-logon** off.

Add no group memberships beyond the `memberOf` grant below. Default Domain Users read access is enough for the ordinary bind and group searches, provided the account can also read `memberOf` as described below. Leave `auth.ldap.search_base` at its default, the whole domain, unless every signing-in account sits under a narrower base. A group given by its CN alone is looked up as `CN=<name>,CN=Users,<auth.ldap.search_base>`, so a narrowed base needs the groups' full DNs.

Place the password at `/etc/gideon/secrets/ldap_bind_password`. `ldapsearch -y` reads that file verbatim, so it must have no trailing newline. The directory is root-owned and mode 0700. Run this Bash command from the box, entering the password at the hidden prompt; it passes the value on stdin and not as a command argument:

```bash
(
  set -e
  set -o pipefail
  umask 077
  IFS= read -rs -p 'LDAP bind password: ' bind_password
  printf '\n'
  printf '%s' "$bind_password" | sudo tee /etc/gideon/secrets/ldap_bind_password >/dev/null
  unset bind_password
)
```

After the write succeeds, run `gideon host provision` again, and its `secrets-dirs` step converges the supplied file to `root:gideon` mode 0440.

Create two Global Security groups. `auth.ldap.users_group` defaults to `GIDEON-Users`, and direct membership of it permits sign-in. `auth.ldap.admins_group` defaults to `GIDEON-Admins`, and direct membership of it grants GIDEON admin access via `gideon users reconcile`; it is also the only directory group allowed into Grafana (§5). Add staff's normal AD accounts to the users group, and put admins in **both** groups, because users-group membership is still the sign-in gate.

If either group, or a group in `auth.ldap.mirror_groups`, lives outside AD's default `Users` container, put its full distinguished name in the corresponding site key rather than only its CN, since a CN alone is looked up in that container. Look it up in PowerShell with `Get-ADGroup GIDEON-Users | Select-Object DistinguishedName`, changing the group name for each lookup. Preflight refuses a group it cannot resolve.

Every signing-in account needs ADUC's **User logon name** on the Account tab, for example `user@example.org`, and accounts created by scripts may lack it. People sign in with `sAMAccountName`, while the frontend, reconcile, and audit records identify them by UPN. The E-mail (`mail`) attribute is not required or read by GIDEON.

Preflight refuses a users-group member with no UPN. It also refuses a member the bind account cannot see through `memberOf`, and for that refusal the thing to check is a delegation that misses an OU, or a member outside `auth.ldap.search_base`.

The bind account must be able to read the `memberOf` back-link on user objects, because the frontend login filter and `gideon users reconcile` use it. Domains that removed *Authenticated Users* from *Pre-Windows 2000 Compatible Access* can hide the attribute.

Grant the bind account read access by adding it to *Pre-Windows 2000 Compatible Access* or by delegating *Read memberOf* on the OU that holds the signing-in accounts. Preflight's `ldap` row refuses until it can see all users-group members this way.

## 2. DNS

The box's resolvers must answer the directory's zone, because three names have to resolve from the box: the site `hostname` to the box itself, `auth.ldap.host` to the domain controllers, and `backup.target.host` to the target if it is a name. Preflight's `hostname` row runs `getent hosts` for the site hostname. Verify that its answer is the box's address. The `ldap` and `backup-ssh` rows exercise the other names.

Create the box and backup-target records in the zone's authoritative DNS, for example `gideon.example.org` and `nas.example.org`, and make sure the directory's domain name resolves to its controllers. Add an associated PTR where a reverse zone exists. Keep static server records from being dynamically updated, and use the zone's default TTL.

If caching resolvers sit in front of the authoritative servers, put the records in the authoritative zone regardless. A lookup made before a record existed can cache NXDOMAIN for the zone's negative TTL (an hour on AD defaults). The symptom is `dig @dc1.example.org gideon.example.org` answering while `getent hosts gideon.example.org` on the box fails.

To clear it, flush **every** caching resolver, then run `sudo resolvectl flush-caches` on the box. Set the caches' upstreams to the domain controllers, or forward the directory zone to them, because a public upstream may answer NXDOMAIN for that zone.

**TNMD example — Pi-hole in front of AD DNS.** Put the zone's records in AD DNS, not in Pi-hole's "Local DNS records". On each Pi-hole, use Settings → Flush DNS cache or run `pihole restartdns`, then flush the box's cache as above. Pi-hole's upstreams are set to the domain controllers, or Pi-hole forwards their zone to them.

## 3. Backup target

The backup target holds GIDEON's off-box copy. Right after each nightly backup run, `backup push` copies the box's backup staging to the target over SSH as one dated snapshot. Preflight's `backup-ssh` row checks beforehand that the box can reach it there, and `backup-protected` checks the target's protected copies when their path is configured.

Both need an SSH account named by `backup.target.user` (default `gideon-backup`) on `backup.target.host`, at port 22, since GIDEON has no backup-target port setting. Authorize the box's backup public key for that account.

Set `backup.target.path` to one directory on one filesystem that supports hard links, and create it, writable by the account. The filesystem needs hard links because each push is hard-linked to the push before it, as the layout below describes.

The target needs `sh`, `rsync`, and a `sha256sum` that accepts `-c -` on stdin, and the account's login shell must run `sh -c` commands. Preflight probes authentication, path writability, and those tools.

Push sends no owner or group (`--no-owner --no-group`). Each set's manifest carries the ownership and modes for restore instead.

Supported targets include Synology DSM 7, QNAP, TrueNAS SCALE, and plain Linux over SSH. On plain Linux the account is an ordinary user with no special privilege. A NAS whose SSH service admits only administrators needs the account in that group, as the example below shows. A Windows file server is not supported.

Choose a target with headroom for the retained snapshots and for the data its protected copies keep after pruning. A quota is optional, and it can protect other data on the target's volume. If the target is a replicated pair, push to the primary. Pruning must remove snapshots from the live directory, because a trash or recycle folder on the share would hoard every pruned snapshot. The path must also be available unattended after a reboot, since an encrypted volume awaiting manual unlock would fail the nightly push.

The server's login can also delete what it pushed, because pruning runs over that same login, so a compromised server could remove the copies in the live directory. Configure the target to make its own protected copies of the backup directory on a separate daily schedule. A protected copy is a read-only point-in-time copy of that directory which the server's login cannot write to or delete. Use immutable snapshots that cannot be deleted before their protection period ends, including by the backup account where it belongs to an administrators group.

The optional `backup.target.protected_path` key names the absolute path on the target that exposes one directory per protected copy. Each copy must contain the contents of `backup.target.path` as they stood at the time of the copy, including the dated snapshot directories with their `push.json` files. Give the backup login read access to every file beneath the dated snapshots. With this key set, `gideon backup drill` reads every file of the newest complete snapshot through this path to test recovery from a protected copy. A login that can list the copies can still fail the fetch. See docs/runbooks/backup-restore.md §3 for the checks and fixes. Add the key only once a target copy holds the marker described below.

Every nightly push makes sure an empty file named `.gideon-protected-marker` stands in the live backup directory, even before the protected path is configured. When the key is set, the push looks for the newest complete dated snapshot among the copies and checks its age against a 36-hour bound. In a copy holding that snapshot, the login attempts to create a probe file and remove the marker. Both attempts must be confirmed refused for the check to pass. A successful create is followed by an attempt to remove the probe. A successful removal leaves the marker absent. The snapshot's files are untouched. With the key set, preflight also ensures the marker stands in the live directory and checks the same permissions without judging age.

This nightly reading tests the login's access through the configured path. It cannot read the target's immutable protection setting or determine whether the target's administrators can delete the copy early. In the target's own administration console, confirm that the newest copy carries an active immutable protection period and read its end date. Refer to docs/runbooks/backup-restore.md §3 for the reading's individual outcomes.

Enable data checksums where the filesystem offers them and monitor the target's disk health, because the target must keep a sound backup copy.

Under `backup.target.path`, each push has a directory named by its UTC time and hard-linked to the previous push. The same name with `.partial` appended marks a push in flight, and old pushes are pruned after `backup.remote_days`. Each completed directory holds `push.json`, the sets, and the encrypted pgBackRest repository, `pgbackrest-cipher/`, as of that push. After the switch, pushes also carry `pgbackrest/` until the last complete local plaintext set ages out. Target snapshots and their protected copies retain the older repository until their own retention removes them (docs/runbooks/backup-restore.md §9).

The repository in each push keeps the newest full backup at least `backup.local_days` old (default 7 days), with every newer backup and the WAL needed to replay them. A nightly run takes a full when more than seven days have passed since the last one finished, so fulls fall about eight days apart. With the defaults and the nightly runs on schedule, one push can therefore reach back up to about 15 days. A push remains in the live target directory for about 30 days with the default `backup.remote_days`, and the example protected copies below can hold it for about another 7 days after it is pruned.

A deleted chat can thus remain recoverable from the target for about 52 days after deletion at those defaults and that example keep. This estimate assumes repository expiry runs nightly, the push's prune finishes, and the target removes its protected copies on schedule. Delayed runs, a changed full-backup schedule, and deferred pruning can lengthen the time. The nightly `backup_push` audit row records the oldest recoverable protected push, when one is found, in `protected.oldest_label` and `protected.oldest_age_days`. Read those fields for the age of the oldest push still held and account for the repository history it carries when assessing how far back recovery can reach.

The ciphered repository and secrets tarball protect database backup contents and secrets on the server before the push. The other file roots, repository file names, sizes, and times, and any retained plaintext repository can still expose readable client material. Keep the backup directory and its protected copies out of any off-site or cloud copy of the target until GIDEON seals the complete sets on the server before pushing.

After `host provision` prints the backup public key, run this on the box, substituting the account and host from `/etc/gideon/site.yaml`:

```bash
sudo ssh-copy-id \
  -i /etc/gideon/secrets/backup_ssh_key.pub \
  -o UserKnownHostsFile=/etc/gideon/backup_known_hosts \
  "<backup.target.user>@<backup.target.host>"
```

The command asks for the target account's password once. At first contact, confirm the target's host key by comparing the fingerprint shown with the one the target's own console reports (`ssh-keygen -lf` on its host key). Confirming places the key in `/etc/gideon/backup_known_hosts`, the trust file `backup push` uses.

If the target does not permit password login, place the printed public-key line in that account's `~/.ssh/authorized_keys` by the target's own means, and confirm its host key in the same trust file.

If key authentication still fails on an OpenSSH target, check the target account's permissions: `chmod 755 ~; chmod 700 ~/.ssh; chmod 600 ~/.ssh/authorized_keys`. Once the key is placed, GIDEON never uses the account's password, so password login may be disabled for it.

Configure the target's daily copy schedule and immutable retention, as in the example below. Leave the protected path key absent until a push has written the marker and the target has taken a copy containing it. On a new installation this is the copy after the first push. After an upgrade to a release that knows the key, wait a day or more until a target copy actually holds the marker a push wrote. Then add `backup.target.protected_path` to `/etc/gideon/site.yaml` and follow the site-file edit procedure in docs/runbooks/install-upgrade.md §4, or the new-key procedure after an upgrade in docs/runbooks/install-upgrade.md §2. A rollback to a release that does not know the key requires removing its line first.

Run `gideon preflight` to check the configured path and the login's two write refusals. Confirm the newest copy's active protection period and end date in the target's console. The next nightly push checks the protected copies' permissions again and judges the newest protected snapshot's age. With the daily noon schedule below, it normally reads the preceding night's push, about 24 hours old.

**TNMD example. Synology DSM 7.2 or later on a DS2422+.** Choose one Btrfs volume. Its shared folder path starts with `/volumeN/`, where N is the volume number, such as `/volume3/gideon-backup`. Prefer a volume with headroom that is isolated from other duties, which at TNMD include office DNS on the same units.

The DS2422+ supports immutable snapshots and volume encryption. For at-rest protection, choose a volume created with volume encryption. DSM makes that choice at volume creation and cannot add or remove encryption afterwards. Arrange unattended mounting of an encrypted volume. In Control Panel → Shared Folder, create `gideon-backup` on the volume and turn **Recycle Bin** off, so pruning removes dated pushes from the live share. Leave shared-folder encryption off for this share because the snapshots of an encrypted shared folder cannot be browsed. Enable data checksums when creating the folder. Compression is optional because much of the payload is already compressed.

Give the `gideon-backup` user Read/Write on this folder and everyone else No access. Create the user with a strong password for the initial key placement, and put it in `administrators`, because DSM's SSH service admits administrators. Deny the user access to all other shares and applications. A quota is optional.

Enable the user home service so `~/.ssh` exists after first login, enable SSH on port 22, and enable the separate rsync service. Without the rsync service, DSM may answer `Permission denied, please try again.` to `rsync --server` even after SSH key authentication succeeds. If that permission wall appears, grant the account the rsync application privilege. Port 873, rsync's own, is not used and may remain firewalled.

In Snapshot Replication, select the `gideon-backup` shared folder and configure its snapshots as follows.

1. Schedule a daily snapshot at 12:00 in office time. This leaves the nightly push that starts after the 01:00 backup outside the snapshot's scheduled hour, because the backup unit has a six-hour window.
2. Enable immutable snapshots and set their protection period. Synology recommends 7 to 14 days; this example uses 7. Set retention to keep all snapshots for the same 7 days, so the target keeps a copy for its full protection period and removes it afterwards.
3. Enable **Make snapshot visible** so the SSH login can browse the copies. When adding `backup.target.protected_path`, use the share's path followed by `/#snapshot`, such as `/volume3/gideon-backup/#snapshot`.

Confirm the newest copy's active protection period and end date in Snapshot Replication.

On a ZFS target that exposes its own snapshots over SSH, the corresponding directory is the filesystem's `.zfs/snapshot`, which holds one directory per point-in-time copy. The protected-copy setup on other targets will be verified by the first office that brings each one, using the same directory shape, confirmed refusals, and the target's own immutable protection.

## 4. Certificates

Preflight's `ldap` row needs the CA root that signs the domain controllers' LDAPS certificates at `/etc/gideon/ca.pem`.

GIDEON connects to the directory by the domain name in `auth.ldap.host`, so each domain controller's LDAPS certificate must carry that name among its SANs, beside the controller's own name. A controller without such a certificate is issued and given one by the office CA's own means before preflight.

Install also needs a TLS certificate for the site `hostname`, with the private key generated on the box and not sent to the CA. Its homes are `/etc/gideon/tls/cert.pem` (0644) and `/etc/gideon/secrets/tls_key`, whose owner and mode the next `gideon host provision` converges to `root:gideon` 0440, as for every supplied secret.

`/etc/gideon/ca.pem` is one PEM file. Where the CA issues from an intermediate, the file holds the root followed by each intermediate, since GIDEON verifies every chain against this file alone. `cert.pem` holds the site certificate first; append the intermediates after it so browsers receive the whole chain.

Export the trusted CA root as PEM from the office's CA or a machine that trusts it, and copy the PEM text to the box. Before installing it, verify a domain controller's live LDAPS certificate against that file:

```bash
openssl verify -CAfile root-ca.pem \
  <(openssl s_client -connect <auth.ldap.host>:636 </dev/null | openssl x509)
```

Then install the PEM with `sudo install -m 0644 root-ca.pem /etc/gideon/ca.pem`.

Generate the site key and CSR on the box, using the site `hostname` as both subject and SAN, so that the key stays there:

```bash
openssl req -new -newkey rsa:3072 -nodes -keyout ~/gideon-tls.key \
  -out ~/gideon-tls.csr -subj "/CN=<hostname>" \
  -addext "subjectAltName=DNS:<hostname>"
```

If the office will set `https_address` ([§6](#6-opening-gideon-from-a-phones-home-screen)), the SAN also names the server's own IPv4 address: `subjectAltName=DNS:<hostname>,IP:<address>`.

Submit the CSR to the office CA and bring back the issued certificate as `~/gideon-tls.pem`, and not the key. Ask for a lifetime of months, a year or more being usual, because GIDEON alerts when fewer than 14 days remain and a shorter certificate would page from the start.

Before installing, check **all three** of these on the box. The subject and SAN must name `hostname`, and the SAN also the address while `https_address` is set or about to be; the chain must verify against `/etc/gideon/ca.pem`, and the two public-key digests must be equal:

```bash
openssl x509 -in ~/gideon-tls.pem -noout -subject -ext subjectAltName
openssl verify -CAfile /etc/gideon/ca.pem ~/gideon-tls.pem
openssl x509 -in ~/gideon-tls.pem -noout -pubkey | sha256sum
openssl pkey -in ~/gideon-tls.key -pubout | sha256sum
```

Install the certificate and key at their fixed homes, then remove the loose key copy:

```bash
sudo install -m 0644 ~/gideon-tls.pem /etc/gideon/tls/cert.pem
sudo install -m 0400 ~/gideon-tls.key /etc/gideon/secrets/tls_key
shred -u ~/gideon-tls.key
gideon host provision
```

To renew, repeat this section's key, CSR, check, and install steps, then run `gideon tls reload`. While `https_address` is set, the renewed certificate keeps the address, since `tls reload` refuses one without it. The reload recreates Caddy, which every browser reaches first, and raises no banner of its own, so once users are on the box, first record a maintenance window with `gideon window set` ([`install-upgrade.md`](install-upgrade.md) §2).

**TNMD example — an office CA on AD CS.** On a domain-joined Windows machine, export the root from its trust store with PowerShell, one command at a time:

```powershell
$ca = Get-ChildItem Cert:\LocalMachine\Root | ? Subject -like "*<your-CA-CN>*" | Sort NotAfter -Descending | Select -First 1
$ca | Export-Certificate -FilePath $env:TEMP\ca.cer
certutil -encode $env:TEMP\ca.cer $env:USERPROFILE\Desktop\root-ca.pem
```

Publish the Web Server template and grant Enroll if this CA has not issued one before. On the Windows machine, submit the CSR. `certreq` writes the issued certificate in Base64 between `BEGIN CERTIFICATE` and `END CERTIFICATE` lines, which is already the PEM form the server reads, so the file it writes is `gideon-tls.pem` itself:

```powershell
certreq -submit -attrib "CertificateTemplate:WebServer" gideon-tls.csr gideon-tls.pem
```

Running `certutil -encode` over that file wraps it in a second layer, which `openssl` refuses as an unsupported certificate. The root export above needs that encoding because `Export-Certificate` writes the binary DER form.

That template's default validity is two years.

## 5. The mail relay, Grafana's sign-in, and egress

The office relay must accept mail from the box and from the sender in `alerts.smtp.from`, sending to `alerts.recipients[]` through `alerts.smtp.host` and `alerts.smtp.port` (25 by default; a submission port such as 587 is set there). Preflight's `smtp` row sends one test message through it.

Configure the relay to offer STARTTLS. Preflight and Grafana use it when offered and require it when `alerts.smtp.user` is set, so credentials never travel in the clear.

The relay's certificate must chain to a CA the box trusts, either a public CA or the office CA at `/etc/gideon/ca.pem`, which Grafana receives in its trust directory. A self-signed relay certificate makes `gideon alerts test` fail with a TLS error; fix the relay's certificate and leave TLS verification as it is.

When `alerts.smtp.user` is set, put its password in `/etc/gideon/secrets/smtp_password`. Use the same Bash command as in §1, changing the prompt to `SMTP password: ` and the `sudo tee` destination to `/etc/gideon/secrets/smtp_password`; it likewise writes no trailing newline. Run `gideon host provision` after the write to converge the file's owner and mode.

Members of the admins group (`auth.ldap.admins_group`), and only they, sign in to `https://<hostname>/grafana/` with their directory accounts. Other users are refused at the form and left as disabled Grafana records. The local `grafana-admin` account is kept for a broken directory.

The box's outbound HTTPS destinations are listed in `config/egress.yaml` in the release's checkout; allow them through the office firewall. Among them, the DCGM exporter image is published only on `nvcr.io` and cAdvisor comes from GHCR, and `registry mirror` needs both.

With `web.search` on, SearXNG and the frontend's page loader reach search engines and result pages, directly or through `egress_proxy`. This is the runtime path by which user-authored text leaves the box, and it runs only after a user turns on search in General and confirms the reminder. Returned destinations vary, so no fixed allowlist names them, and `web.search: off` removes the feature and its service.

## 6. Opening GIDEON from a phone's home screen

Mobile device management (MDM) can distribute a Web Clip, an icon that opens a website from an iPhone's home screen. The MDM may also install a per-app VPN whose domain rule for Safari and home-screen web apps captures GIDEON's hostname. If that VPN cannot reach the server, an HTTPS URL using the server's IPv4 address can reach GIDEON over the device VPN instead. The device VPN's clients must be allowed to reach HTTPS under the site's network lists as described in [docs/runbooks/install-upgrade.md §1](install-upgrade.md).

Once users are on the server, announce and record a maintenance window with `gideon window set` before starting the certificate work. See [docs/runbooks/install-upgrade.md §2](install-upgrade.md) for timing and command options. The certificate reload recreates Caddy, which every browser reaches, and raises no banner of its own. The subsequent apply brings the running services in line with the site file and recreates Caddy and Open WebUI, the frontend. One window can cover both interruptions.

With `https_address` still unset, reissue the certificate with the server's IPv4 address in its SAN and install the certificate and key by [§4](#4-certificates). Run `gideon tls reload` to pick up the new certificate and verify the hostname first.

Upgrade to a release whose `config/site.example.yaml` lists `https_address` before adding that key to `/etc/gideon/site.yaml`. Set it to the server's own IPv4 address, for example `https_address: 192.0.2.10`, then run `gideon apply` to converge the stack. The apply refuses if the certificate lacks the address.

Distribute a managed Web Clip (`com.apple.webClip.managed`) through MDM with `URL` set to the address's HTTPS origin (for example, `https://192.0.2.10`), `FullScreen` set to true, a `Label` such as GIDEON, and an `Icon`. An optional on-demand rule on the device VPN can connect that VPN when the clip opens.

People sign in once at each origin because the hostname and address have separate session cookies. Use the hostname for Grafana, since the links it generates use that hostname. If the server's address changes, reissue the certificate with the new address, update `https_address`, and distribute the Web Clip with its new URL. Keep the old address in the certificate until the switch so the reload can still verify the configured address.

If a browser page suits the office's needs, distribute a Web Clip through MDM with the hostname URL and `TargetApplicationBundleIdentifier` set to Chrome's application bundle identifier. That clip opens the hostname in Chrome and the additional HTTPS origin is unnecessary.
