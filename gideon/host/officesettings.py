"""Office settings, their trade-offs and the commands to run after an edit."""

from dataclasses import dataclass
from typing import Literal

from gideon.host import report
from gideon.host.site import FIELD_REGISTRY, FieldSpec


@dataclass(frozen=True, slots=True)
class Entry:
    label: str
    description: str
    trade_off: str
    kind: Literal["fact", "policy"]
    by_hand: str | None = None


@dataclass(frozen=True, slots=True)
class FixedSetting:
    label: str
    value: str
    reason: str
    home_path: str
    home_name: str


@dataclass(frozen=True, slots=True)
class SiteSetting:
    spec: FieldSpec
    entry: Entry
    follow_ups: tuple[str, ...]


_TARGET_SETUP = (
    "Before the edit, prepare the backup account, the server's backup key, and a writable "
    "directory on the new target, as docs/runbooks/office-services-setup.md §3 describes. "
    "The preflight run below reports the result in its `backup-ssh` row."
)

ENTRIES = {
    "office.name": Entry(
        label="Full office name",
        description="The instructions for General and Legal chats use the office's full name.",
        trade_off="A wrong name can make the instructions appear to come from another office.",
        kind="fact",
    ),
    "office.short_name": Entry(
        label="Office abbreviation",
        description="The dashboard title and alert emails identify the office by this short name.",
        trade_off="Offices that share an abbreviation can have trouble telling their alerts apart.",
        kind="fact",
    ),
    "office.timezone": Entry(
        label="Office time zone",
        description=(
            "The server uses this IANA time zone for its clock, containers and scheduled tasks."
        ),
        trade_off="The wrong zone can move backups and maintenance into working hours.",
        kind="fact",
        by_hand=(
            "The timezone step can change the server's time zone only if the current zone "
            "is `UTC` or `Etc/UTC`. It refuses to replace any other zone. To change it "
            "by hand, follow docs/runbooks/install-upgrade.md §10."
        ),
    ),
    "hostname": Entry(
        label="Server name",
        description=(
            "This DNS name is the web address users open over HTTPS. The server also uses it in "
            "links to the dashboard."
        ),
        trade_off=(
            "Users may be unable to connect securely if DNS points elsewhere or the certificate "
            "omits the name."
        ),
        kind="fact",
    ),
    "https_address": Entry(
        label="Alternative web address",
        description=(
            "Users can also open the site over HTTPS at this IPv4 address on the server if a "
            "VPN interferes with access by name."
        ),
        trade_off=(
            "The server's certificate must also cover this address, and the server's checks "
            "refuse the setting until it does."
        ),
        kind="fact",
    ),
    "lan_cidrs": Entry(
        label="Office networks",
        description=(
            "Computers in these IPv4 ranges can reach the web interface over HTTPS "
            "and connect to the server over SSH."
        ),
        trade_off=(
            "An overly broad range exposes both services to more computers. "
            "Leaving out an administrator's network can cut off remote access."
        ),
        kind="fact",
    ),
    "https_only_cidrs": Entry(
        label="Networks with web access only",
        description=(
            "These IPv4 ranges grant HTTPS access to the web interface. "
            "A separate rule can still grant SSH access to the same address."
        ),
        trade_off=(
            "Adding a range lets every computer on it reach the sign-in page. "
            "Leaving the list empty limits web access to the office networks."
        ),
        kind="policy",
    ),
    "ssh_only_cidrs": Entry(
        label="Networks with SSH access only",
        description=(
            "These IPv4 ranges let administrators connect over SSH under the server's "
            "login limits. Web access requires a separate rule."
        ),
        trade_off=(
            "Each added range exposes the SSH service to more computers. "
            "Removing a range can cut off administrators who connect through it."
        ),
        kind="policy",
    ),
    "jurisdiction.circuit": Entry(
        label="Federal appeals court",
        description=(
            "Enter the CourtListener ID of the office's federal circuit. The server gives its "
            "decisions priority in legal research."
        ),
        trade_off=(
            "The wrong circuit can give priority to decisions from outside the office's "
            "jurisdiction."
        ),
        kind="fact",
    ),
    "jurisdiction.districts": Entry(
        label="Federal district courts",
        description=(
            "These CourtListener IDs identify the districts used to rank and label court "
            "decisions."
        ),
        trade_off=(
            "Omitting a district can lower the priority of its decisions. Adding a district "
            "here does not download its opinions."
        ),
        kind="fact",
    ),
    "jurisdiction.states": Entry(
        label="State courts",
        description=(
            "Enter the CourtListener ID of each home state's highest court. The server uses "
            "`courts.yaml` to include that state's appellate courts in the ranking."
        ),
        trade_off=(
            "A wrong state gives its courts priority in research. The installation checks warn "
            "if the collection lacks appellate decisions from a listed state."
        ),
        kind="fact",
    ),
    "auth.ldap.host": Entry(
        label="Active Directory domain",
        description=(
            "The server uses this domain name to reach the office's domain controllers for "
            "directory sign-in and time synchronization."
        ),
        trade_off="Naming a single controller can leave both services dependent on that computer.",
        kind="fact",
    ),
    "auth.ldap.port": Entry(
        label="Directory service port",
        description="The server connects to Active Directory on this TCP port using LDAP over TLS.",
        trade_off=(
            "A closed port or a service that cannot negotiate TLS prevents directory sign-in."
        ),
        kind="fact",
    ),
    "auth.ldap.search_base": Entry(
        label="Directory search starting point",
        description=(
            "This distinguished name identifies the part of Active Directory to search for "
            "accounts."
        ),
        trade_off=(
            "A narrow search can miss authorized users. A wider search includes more directory "
            "entries."
        ),
        kind="fact",
    ),
    "auth.ldap.bind_user": Entry(
        label="Directory lookup account",
        description=(
            "The server uses this service account to look up users and groups in Active "
            "Directory."
        ),
        trade_off=(
            "The account needs permission to read group memberships. Extra privileges increase "
            "the damage a compromised account could cause."
        ),
        kind="fact",
    ),
    "auth.ldap.users_group": Entry(
        label="Sign-in group",
        description=(
            "Direct members of this Active Directory group may sign in. Use the full "
            "distinguished name for a group outside the default Users container."
        ),
        trade_off=(
            "A broad group admits more users. Membership through a nested group alone does not "
            "grant access."
        ),
        kind="fact",
    ),
    "auth.ldap.admins_group": Entry(
        label="Administrators group",
        description=(
            "Users who have signed in once and belong directly to both this group and the "
            "sign-in group get the administrator role at the nightly 03:00 user check, which "
            "can also be run at once (docs/runbooks/office-services-setup.md §1). Its direct "
            "members also get the Admin role in the monitoring dashboard when they next sign "
            "in to it."
        ),
        trade_off=(
            "A mistaken membership can give someone access to other users' chats and "
            "administration of the monitoring dashboard."
        ),
        kind="fact",
    ),
    "auth.ldap.mirror_groups": Entry(
        label="Groups available for sharing",
        description=(
            "The server copies direct memberships from these directory groups so users can "
            "select them when sharing."
        ),
        trade_off=(
            "A group with more members than expected can expose shared material to unintended "
            "readers. These groups alone do not grant sign-in access."
        ),
        kind="fact",
    ),
    "auth.session_hours": Entry(
        label="Sign-in session length",
        description="This sets how many hours a web session lasts.",
        trade_off=(
            "Short sessions require more frequent sign-ins. Long sessions give someone with a "
            "stolen session token more time to use it."
        ),
        kind="policy",
    ),
    "backup.target.host": Entry(
        label="Backup server",
        description="This is the SSH host that receives dated backups through rsync.",
        trade_off=(
            "An unreachable host prevents the office from sending new backups off the server."
        ),
        kind="fact",
        by_hand=_TARGET_SETUP,
    ),
    "backup.target.path": Entry(
        label="Backup directory",
        description=(
            "The backup server stores dated snapshots under this directory on one filesystem."
        ),
        trade_off=(
            "A directory on the wrong volume can run out of space or fall outside the storage "
            "system's snapshot schedule."
        ),
        kind="fact",
        by_hand=_TARGET_SETUP,
    ),
    "backup.target.user": Entry(
        label="Backup account",
        description=(
            "The server signs in over SSH as this account to transfer backups and check the "
            "destination."
        ),
        trade_off=(
            "Insufficient permissions can stop transfers. Administrator privileges expose more "
            "of the backup server if the account is compromised."
        ),
        kind="fact",
        by_hand=_TARGET_SETUP,
    ),
    "backup.target.protected_path": Entry(
        label="Read-only backup copies",
        description=(
            "This absolute path lets the server check the backup system's own read-only copies "
            "of the backup directory."
        ),
        trade_off=(
            "Without the path the server cannot verify those copies. The backup system needs "
            "its own snapshot schedule."
        ),
        kind="fact",
        by_hand=(
            "Before the edit, confirm that the path holds one directory per read-only copy, as "
            "docs/runbooks/office-services-setup.md §3 describes. The preflight run below "
            "reports in its `backup-protected` row whether those copies refuse writes."
        ),
    ),
    "backup.local_days": Entry(
        label="Local backup retention",
        description=(
            "The server keeps nightly files locally for this many days. It also keeps "
            "enough database backups to restore to a point in time at least that far back."
        ),
        trade_off=(
            "A longer window takes more disk space. A shorter one gives staff less time to "
            "discover a problem before older backups expire."
        ),
        kind="policy",
    ),
    "backup.remote_days": Entry(
        label="Remote backup retention",
        description=(
            "This sets how long dated backups stay in the writable directory on the backup "
            "server."
        ),
        trade_off=(
            "Longer retention uses more storage. Read-only snapshots may still contain backups "
            "after the server removes them from the directory."
        ),
        kind="policy",
    ),
    "backup.drill_interval": Entry(
        label="Restore test frequency",
        description=(
            "This sets how often the server schedules a test restore on a Saturday at 04:00 "
            "office time."
        ),
        trade_off=(
            "More frequent tests use server resources more often. Longer intervals can delay "
            "discovery of a backup that cannot be restored."
        ),
        kind="policy",
    ),
    "alerts.smtp.host": Entry(
        label="Outgoing mail server",
        description="The server sends alert email through this SMTP relay.",
        trade_off="An unreachable relay can leave staff unaware of an outage.",
        kind="fact",
    ),
    "alerts.smtp.from": Entry(
        label="Alert sender address",
        description="This address appears in the From field of alert emails.",
        trade_off=(
            "The relay or a recipient's spam filter may reject mail from an unapproved address."
        ),
        kind="fact",
    ),
    "alerts.smtp.user": Entry(
        label="Mail relay account",
        description=(
            "For a relay that requires sign-in, supply this account and its password "
            "separately. The relay must offer STARTTLS to protect the password."
        ),
        trade_off=(
            "Leaving the name empty requires a relay that accepts mail from the server without "
            "authentication. Supplying a password alone fails the installation checks."
        ),
        kind="fact",
    ),
    "alerts.smtp.port": Entry(
        label="Mail relay port",
        description="The server connects to the SMTP relay on this TCP port.",
        trade_off=(
            "A port blocked by the firewall or reserved for a different mail protocol prevents "
            "alert delivery."
        ),
        kind="fact",
    ),
    "alerts.recipients": Entry(
        label="Urgent alert recipients",
        description="These email addresses receive alerts that need immediate attention.",
        trade_off=(
            "An outdated list can send details about the server to the wrong people "
            "or leave an outage unreported to the staff who can fix it."
        ),
        kind="fact",
    ),
    "hardware_profile": Entry(
        label="Server hardware profile",
        description=(
            "This name selects the model configuration and hardware requirements in "
            "`models.lock`."
        ),
        trade_off=(
            "An unknown name stops installation. A profile that requires more disk space than "
            "the server has can fail the storage check."
        ),
        kind="fact",
    ),
    "registry": Entry(
        label="Container image registry",
        description=(
            "Docker uses this registry and repository prefix to locate the container images "
            "listed in `images.lock`."
        ),
        trade_off=(
            "A wrong prefix can prevent image downloads. When the docker-engine step writes "
            "this setting, it restarts Docker and every container on the server with it."
        ),
        kind="fact",
        by_hand=(
            "For a registry on the libvirt bridge network, the docker-engine step "
            "adds an HTTP exception to Docker's list if the list is absent or empty. "
            "It refuses to add a new address to a nonempty list. Changing the address "
            "or removing the site key leaves the old exception in place. Review the "
            "list with the other administrators. See docs/runbooks/install-upgrade.md §10."
        ),
    ),
    "egress_proxy": Entry(
        label="Outbound proxy",
        description=(
            "The server uses this proxy for outbound requests including package downloads, "
            "Docker image downloads and web searches."
        ),
        trade_off=(
            "An unreachable proxy can block updates and searches. When the docker-engine step "
            "writes this setting, it restarts Docker and every container on the server with it."
        ),
        kind="fact",
        by_hand=(
            "The egress-proxy step updates or removes the proxy for APT. The docker-engine "
            "step sets missing proxy entries but refuses to replace a different proxy. "
            "It leaves Docker's old proxy in place when you clear the site value. "
            "Change or remove Docker's proxy entries "
            "by hand as described in docs/runbooks/install-upgrade.md §10."
        ),
    ),
    "docker_address_pool": Entry(
        label="Docker network address range",
        description=(
            "Docker allocates container networks from this IPv4 range. Leaving it empty on a "
            "new installation lets Docker choose the range."
        ),
        trade_off=(
            "An overlap with office networks can prevent containers from reaching the directory "
            "or mail server. When the docker-engine step writes this setting, it restarts "
            "Docker and every container on the server with it."
        ),
        kind="fact",
        by_hand=(
            "The docker-engine step can set an absent or empty pool list. It refuses "
            "to replace a different pool and keeps the old pool when you clear the site "
            "value. Follow docs/runbooks/install-upgrade.md §10 to change or remove it."
        ),
    ),
    "web.search": Entry(
        label="Web search",
        description=(
            "Turning this on makes web search available in General chat. Turning it off stops "
            "the search service."
        ),
        trade_off=(
            "Searches can send text from a chat to internet search engines. Turning search off "
            "prevents users from looking up current web information through chat."
        ),
        kind="policy",
    ),
    "web.engines": Entry(
        label="Web search providers",
        description="These are the search engines the server can query when web search is on.",
        trade_off=(
            "Adding providers can widen the search and send the query to more companies. "
            "Providers that block automated requests may return no results."
        ),
        kind="policy",
    ),
    "web.domain_filter": Entry(
        label="Web result domains",
        description=(
            "This list limits search results to the named domains and their subdomains. Enter "
            "lowercase domain names. An empty list allows any domain."
        ),
        trade_off=(
            "A short list can exclude useful sources. The search providers still receive the "
            "query even when the filter excludes all their results."
        ),
        kind="policy",
    ),
    "retention.chats": Entry(
        label="Chat and upload retention",
        description=(
            "Each night the server deletes chats that have been idle for longer than this "
            "interval, along with their uploads. This includes pinned and archived chats."
        ),
        trade_off=(
            "Longer retention gives users more time to return to their work and leaves "
            "sensitive material on the server longer."
        ),
        kind="policy",
    ),
    "retention.kept_turns": Entry(
        label="Rated answers kept for review",
        description=(
            "This sets how long the server saves rated Legal questions and answers for review "
            "after the last update to the rating. Enabling it displays a notice to users."
        ),
        trade_off=(
            "A longer interval gives staff more time to review answers and keeps sensitive "
            "questions on file longer. Turning this off removes review copies at the next "
            "nightly cleanup."
        ),
        kind="policy",
    ),
    "prompt_logging": Entry(
        label="Prompt logging",
        description=(
            "The server logs information about requests without recording the prompt text in "
            "the prompt log."
        ),
        trade_off=(
            "This release has no full-text prompt log, so administrators cannot use the log "
            "to read what users typed."
        ),
        kind="policy",
    ),
}

SITE_HOME = "gideon/host/site.py"
DECLARED_FIXED = (
    FixedSetting(
        label="Administrators can open users' chats",
        value="yes",
        reason="The nightly cleanup needs this access to read chats and delete those that expire.",
        home_path="gideon/host/render/owui.py",
        home_name="ENABLE_ADMIN_CHAT_ACCESS",
    ),
    FixedSetting(
        label="Users can export their chats",
        value="yes",
        reason="Export stays enabled until a release lets the office choose whether to allow it.",
        home_path="compose/open-webui/permissions.yaml",
        home_name="chat.export",
    ),
)

PROVISION_STEPS = {
    "lan_cidrs": ("firewall",),
    "https_only_cidrs": ("firewall",),
    "ssh_only_cidrs": ("firewall",),
    "auth.ldap.host": ("time-sync",),
    "office.timezone": ("timezone",),
    "egress_proxy": ("egress-proxy", "docker-engine"),
    "docker_address_pool": ("docker-engine",),
    "registry": ("docker-engine",),
}

# Preflight judges the new value against the server before apply relies on it: the
# profile's data-volume and hardware floors, and the backup target's reach and copies.
CHECKS_BEFORE_APPLY = {
    "hardware_profile": "preflight",
    "backup.target.host": "preflight",
    "backup.target.path": "preflight",
    "backup.target.user": "preflight",
    "backup.target.protected_path": "preflight",
}


def _command(path: str) -> str:
    # A page read beside the server names the installed command, whatever form this run has.
    return report.command(path, force_installed=True)


def follow_ups(path: str) -> tuple[str, ...]:
    """Order host changes and checks before applying the site file."""
    commands = [_command(f"host provision --only {step}") for step in PROVISION_STEPS.get(path, ())]
    if path in CHECKS_BEFORE_APPLY:
        commands.append(_command(CHECKS_BEFORE_APPLY[path]))
    commands.append(_command("apply"))
    if path.startswith("alerts."):
        commands.append(_command("alerts test"))
    return tuple(commands)


def site_settings() -> tuple[SiteSetting, ...]:
    """Join office guidance to the site fields in site file order."""
    settings = []
    for spec in FIELD_REGISTRY:
        if spec.path not in ENTRIES:
            raise ValueError(f"Missing office setting for {spec.path}")
        settings.append(SiteSetting(spec, ENTRIES[spec.path], follow_ups(spec.path)))
    return tuple(settings)


def adjustable_settings() -> tuple[SiteSetting, ...]:
    return tuple(setting for setting in site_settings() if len(setting.spec.allowed_values) != 1)


def fixed_settings() -> tuple[FixedSetting, ...]:
    return DECLARED_FIXED + tuple(
        FixedSetting(
            label=setting.entry.label,
            value=setting.spec.allowed_values[0],
            reason=setting.entry.trade_off,
            home_path=SITE_HOME,
            home_name=setting.spec.path,
        )
        for setting in site_settings()
        if len(setting.spec.allowed_values) == 1
    )
