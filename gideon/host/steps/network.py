"""Network and time-synchronization provisioning steps."""

import ipaddress
import re
from pathlib import Path
from typing import NamedTuple

from gideon.host.cotenants import guard
from gideon.host.steps import (
    BOX_WIDE_SHORTFALL_FIX,
    LIBVIRT_BRIDGE_CIDR,
    BoxWideSetting,
    CheckResult,
    Disposition,
    ProvisionContext,
    Step,
    StepFailure,
    apt_install,
    box_wide_shortfall,
    package_installed,
    site_required,
)
from gideon.host.steps.accounts import (
    SSHD_RANGE_POLICY,
    SSHD_READ_FIX,
    ssh_range_allowgroups,
    ssh_range_policy_text,
    ssh_range_precedence,
    ssh_range_rate_limit,
    ssh_range_shortfalls,
    sshd_config_test,
    sshd_effective,
)
from gideon.host.sysio import Host

UFW_TAG = "gideon-provision"
AFTER_RULES = Path("/etc/ufw/after.rules")
CHAIN = "gideon-docker-user"
SHARED_CHAIN = "DOCKER-USER"
_FIREWALL_BEGIN = "# GIDEON BEGIN provision:firewall"
_FIREWALL_END = "# GIDEON END provision:firewall"
_LEGACY_BEGIN = "# BEGIN gideon-provision docker-user"
_LEGACY_END = "# END gideon-provision docker-user"
_FIREWALL_BLOCK = re.compile(
    rf"\n?{re.escape(_FIREWALL_BEGIN)}\n.*?{re.escape(_FIREWALL_END)}\n", re.DOTALL
)
_LEGACY_BLOCK = re.compile(
    rf"\n?{re.escape(_LEGACY_BEGIN)}\n.*?{re.escape(_LEGACY_END)}\n", re.DOTALL
)
# The one rule GIDEON places in the shared chain, as `iptables -S` prints it.
_JUMP_SPEC = f"-m comment --comment {UFW_TAG} -j {CHAIN}"
_JUMP = f"-A {SHARED_CHAIN} {_JUMP_SPEC}"
DOCKER_USER_UNIT = Path("/etc/systemd/system/gideon-docker-user.service")
DOCKER_USER_SERVICE = DOCKER_USER_UNIT.stem
# ufw loads after.rules at boot before Docker has created the shared chain, so
# the jump is installed by this unit between the two: the chain is created only
# when absent (Docker keeps a present one and its rules), and the jump inserted
# only when none is present, so a re-run never moves or repeats it.
_DOCKER_USER_UNIT_TEXT = (
    "[Unit]\n"
    f"Description=GIDEON firewall jump from {SHARED_CHAIN} into {CHAIN}\n"
    "After=ufw.service\n"
    "Before=docker.service\n"
    "\n"
    "[Service]\n"
    "Type=oneshot\n"
    f"ExecStart=-/usr/sbin/iptables -w -N {SHARED_CHAIN}\n"
    f'ExecStart=/bin/sh -c "/usr/sbin/iptables -w -C {SHARED_CHAIN} {_JUMP_SPEC}'
    f' || /usr/sbin/iptables -w -I {SHARED_CHAIN} 1 {_JUMP_SPEC}"\n'
    "\n"
    "[Install]\n"
    "WantedBy=multi-user.target\n"
)
# Packets arriving from a Docker bridge are container-originated (egress or
# inter-container) and must never meet the published-port rules; the default
# bridge is docker0 and every user-defined network is a br-<id> bridge.
_DOCKER_BRIDGES = ("docker0", "br-+")
# Docker-published ports and who may reach them: Caddy's 443 from both site
# allow-lists, and the registry's 5000 from the acceptance VM's bridge only.
_PUBLISHED_PORTS = (443, 5000)
_DOCKER_FIX = (
    "Rewrite GIDEON's firewall block in /etc/ufw/after.rules from "
    "site.lan_cidrs and site.https_only_cidrs (site.ssh_only_cidrs grants SSH alone), "
    "reload ufw, and start gideon-docker-user.service, then re-run provision."
)
_UFW_RULE = re.compile(
    r"^\[\s*(\d+)\]\s+(\d+)/tcp\s+ALLOW IN\s+(\S+).*#\s*gideon-provision\s*$"
)
CHRONY_SOURCES = Path("/etc/chrony/sources.d/gideon.sources")
_CHRONY_FIX = "Configure chrony for the office domain controllers, then re-run provision."
WAIT_ONLINE_DROPIN = Path(
    "/etc/systemd/system/systemd-networkd-wait-online.service.d/gideon.conf"
)
_WAIT_ONLINE_TEXT = (
    "[Service]\n"
    "ExecStart=\n"
    "ExecStart=/usr/lib/systemd/systemd-networkd-wait-online --any\n"
)
_WAIT_ONLINE_FIX = (
    f"Create {WAIT_ONLINE_DROPIN} with the any-link wait command, then re-run provision."
)
_UFW_FIX = (
    "Configure the tagged firewall rules from site.lan_cidrs, "
    "site.https_only_cidrs, and site.ssh_only_cidrs, then re-run provision."
)
_SSH_POLICY_FIX = f"Run provision, which converges {SSHD_RANGE_POLICY} from site.ssh_only_cidrs."
_SSH_RELOAD_FIX = "Repair the ssh service so it can reload, then re-run provision."
# sshd reads a keyword in any case, optionally quoted, and separated by spaces, tabs, or "=".
_MATCH_ADDRESS = re.compile(r'^\s*"?match"?[\s=]+"?address"?[\s=]+(\S+)', re.IGNORECASE)
_INCOMING_POLICY = re.compile(r"Default:\s*(\w+)\s*\(incoming\)")
_UFW_READ_FIX = "Repair ufw so its status can be read, then re-run provision."


def _incoming_policy(context: ProvisionContext) -> str | None:
    try:
        result = context.host.run(["ufw", "status", "verbose"])
    except OSError:
        return None
    if result.returncode != 0:
        return None
    match = _INCOMING_POLICY.search(result.stdout)
    return match.group(1).lower() if match is not None else None


def _policy_refusal(context: ProvisionContext, setting: BoxWideSetting) -> CheckResult | None:
    policy = _incoming_policy(context)
    if policy is None:
        return CheckResult(
            Disposition.UNFIXABLE,
            "ufw status verbose could not report the default incoming policy",
            _UFW_READ_FIX,
        )
    if policy in {"deny", "reject"}:
        return None
    needed = "deny (incoming)" if policy == "allow" else "deny or reject (incoming)"
    return CheckResult(
        Disposition.UNFIXABLE,
        box_wide_shortfall(setting, f"{policy} (incoming)", needed),
        BOX_WIDE_SHORTFALL_FIX,
    )


def _status_active(stdout: str) -> bool:
    return any(line.strip() == "Status: active" for line in stdout.splitlines())


def ufw_active(host: Host) -> bool | None:
    """Read whether ufw is active, or None when its status cannot be read."""

    try:
        result = host.run(["ufw", "status"])
    except OSError:
        return None
    if result.returncode != 0:
        return None
    return _status_active(result.stdout)


def _ufw_rules(
    context: ProvisionContext,
) -> tuple[bool, list[tuple[int, str, int]]] | None:
    try:
        result = context.host.run(["ufw", "status", "numbered"])
    except OSError:
        return None
    if result.returncode != 0:
        return None
    active = _status_active(result.stdout)
    rules: list[tuple[int, str, int]] = []
    for line in result.stdout.splitlines():
        if UFW_TAG not in line:
            continue
        match = _UFW_RULE.match(line.strip())
        if match is None:
            return None
        source = match.group(3)
        try:
            cidr = str(ipaddress.ip_network("0.0.0.0/0" if source == "Anywhere" else source))
        except ValueError:
            return None
        rules.append((int(match.group(1)), cidr, int(match.group(2))))
    return active, rules


def _docker_user_rule(chain: str, match: str, target: str) -> str:
    matched = f" {match}" if match else ""
    return f"-A {chain}{matched} -m comment --comment {UFW_TAG} -j {target}"


def _docker_user_rules(lan_cidrs: list[str], https_only_cidrs: list[str]) -> list[str]:
    """Rules reached through DOCKER-USER that protect Docker-published ports.

    Docker's own chains run before ufw's INPUT rules, so a port Compose
    publishes (Caddy's 443) is otherwise reachable from any routed network.
    Matching on the connection's original destination port needs no LAN
    interface name; anything arriving from a Docker bridge returns first, so
    container egress is judged by where it came from, never by its address.
    DOCKER-USER sits first in FORWARD and jumps into GIDEON's chain. The drops
    name the Docker bridges the packet is forwarded INTO, so the acceptance
    VM's NAT egress to any HTTPS host is not judged. The final RETURN resumes
    DOCKER-USER at the rule after the jump.
    """

    port = "-p tcp -m conntrack --ctorigdstport {port} --ctdir ORIGINAL"
    rules = [_docker_user_rule(CHAIN, "-m conntrack --ctstate RELATED,ESTABLISHED", "RETURN")]
    rules += [_docker_user_rule(CHAIN, f"-i {bridge}", "RETURN") for bridge in _DOCKER_BRIDGES]
    rules += [
        _docker_user_rule(CHAIN, f"-s {cidr} {port.format(port=443)}", "RETURN")
        for cidr in lan_cidrs + https_only_cidrs
    ]
    rules.append(_docker_user_rule(CHAIN, f"-s {LIBVIRT_BRIDGE_CIDR} {port.format(port=5000)}", "RETURN"))
    rules += [
        _docker_user_rule(CHAIN, f"-o {bridge} {port.format(port=published)}", "DROP")
        for published in _PUBLISHED_PORTS
        for bridge in _DOCKER_BRIDGES
    ]
    rules.append(_docker_user_rule(CHAIN, "", "RETURN"))
    return rules


def _docker_user_block(lan_cidrs: list[str], https_only_cidrs: list[str]) -> str:
    """GIDEON's marked block, declaring its own chain and never the shared one.

    ufw loads after.rules with iptables-restore --noflush, under which a chain
    the file declares is flushed and rebuilt from the file (verified live on
    the reference box): right for GIDEON's chain, and the reason DOCKER-USER,
    which other applications add to, is never declared here.
    """

    lines = [
        _FIREWALL_BEGIN,
        "*filter",
        f":{CHAIN} - [0:0]",
        *_docker_user_rules(lan_cidrs, https_only_cidrs),
        "COMMIT",
        _FIREWALL_END,
    ]
    return "\n".join(lines) + "\n"


def _current_block(text: str) -> tuple[str, bool] | None:
    legacy = _LEGACY_BLOCK.search(text)
    if legacy is not None:
        return legacy.group(0).lstrip("\n"), True
    current = _FIREWALL_BLOCK.search(text)
    return None if current is None else (current.group(0).lstrip("\n"), False)


def _with_block(text: str, block: str) -> str:
    stripped = without_block(text).rstrip("\n")
    return f"{stripped}\n\n{block}"


def without_block(text: str) -> str:
    """Remove either GIDEON firewall marker block, preserving other lines."""

    stripped = _FIREWALL_BLOCK.sub("\n", text)
    stripped = _LEGACY_BLOCK.sub("\n", stripped).rstrip("\n")
    return f"{stripped}\n" if stripped else ""


def _iptables_rules(context: ProvisionContext, chain: str) -> list[str] | None:
    try:
        result = context.host.run(["iptables", "-w", "-S", chain])
    except OSError:
        return None
    if result.returncode != 0:
        return []
    return [line for line in result.stdout.splitlines() if line.startswith("-A ")]


def tagged(line: str) -> bool:
    tokens = line.split()
    return any(
        first == "--comment" and second == UFW_TAG
        for first, second in zip(tokens, tokens[1:], strict=False)
    )


class _DesiredRule(NamedTuple):
    """One wanted allow: its canonical network, the entry's own text, and its site key."""

    network: str
    port: int
    source: str
    key: str


def _desired_rules(context: ProvisionContext) -> list[_DesiredRule]:
    assert context.site is not None
    return sorted(
        _DesiredRule(str(ipaddress.ip_network(cidr)), port, cidr, f"{key}[{index}]")
        for key, cidrs, ports in (
            ("lan_cidrs", context.site.lan_cidrs, (22, 443)),
            ("https_only_cidrs", context.site.https_only_cidrs, (443,)),
            ("ssh_only_cidrs", context.site.ssh_only_cidrs, (22,)),
        )
        for index, cidr in enumerate(cidrs)
        for port in ports
    )


def _rule_changes(
    context: ProvisionContext, current: list[tuple[int, str, int]]
) -> tuple[list[_DesiredRule], list[tuple[int, int]]]:
    """Return the rules to add and the (number, port) of each to delete, highest first."""

    missing = _desired_rules(context)
    stale: list[tuple[int, int]] = []
    for number, network, port in sorted(current, reverse=True):
        rule = next((rule for rule in missing if rule[:2] == (network, port)), None)
        if rule is None:
            stale.append((number, port))
        else:
            missing.remove(rule)
    return missing, stale


def _changes_detail(missing: list[_DesiredRule], stale: list[tuple[int, int]]) -> str:
    # A range removed from the site file has no placeholder left to redact it
    # with, so a stale rule is named by its ufw number and never by its source.
    parts = [f"port {rule.port} for {rule.key} is missing" for rule in missing]
    parts += [f"rule {number} on port {port} is stale" for number, port in reversed(stale)]
    return f"tagged UFW rules differ from the site file: {'; '.join(parts)}"


def _range_allow_index(context: ProvisionContext, rule: tuple[int, str, int]) -> int | None:
    """Name the first SSH-only range admitted by a tagged allow, by overlap."""

    assert context.site is not None
    _, source, port = rule
    if port != 22 or not context.site.ssh_only_cidrs:
        return None
    network = ipaddress.ip_network(source)
    if isinstance(network, ipaddress.IPv4Network):
        for index, cidr in enumerate(context.site.ssh_only_cidrs):
            if network.overlaps(ipaddress.IPv4Network(cidr)):
                return index
    return None


def _read_ssh_policy(host: Host, *, wanted: str | None) -> str | None | CheckResult:
    try:
        if wanted is None and not host.exists(SSHD_RANGE_POLICY):
            return None
        return host.read_text(SSHD_RANGE_POLICY)
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError):
        return CheckResult(
            Disposition.UNFIXABLE,
            f"cannot read {SSHD_RANGE_POLICY}",
            f"Correct access to {SSHD_RANGE_POLICY}, then re-run provision.",
        )


def _ssh_read_refusal(setting: BoxWideSetting, reading: CheckResult, scope: str) -> CheckResult:
    return CheckResult(
        Disposition.UNFIXABLE,
        box_wide_shortfall(setting, f"{reading.detail} for {scope}", "readable sshd settings"),
        reading.fix,
    )


def _ssh_effective_refusal(context: ProvisionContext, setting: BoxWideSetting) -> CheckResult | None:
    assert context.site is not None
    for index, cidr in enumerate(context.site.ssh_only_cidrs):
        network = ipaddress.IPv4Network(cidr)
        addresses: tuple[ipaddress.IPv4Address, ...] = (network.network_address,)
        if network.num_addresses > 1:
            addresses = (*addresses, network.broadcast_address)
        scope = f"ssh_only_cidrs[{index}]"
        for address in addresses:
            reading = sshd_effective(context.host, address=str(address))
            if isinstance(reading, CheckResult):
                return _ssh_read_refusal(setting, reading, scope)
            shortfalls = ssh_range_shortfalls(reading)
            if shortfalls:
                keyword, found, needed = shortfalls[0]
                return CheckResult(
                    Disposition.UNFIXABLE,
                    box_wide_shortfall(setting, f"{keyword} {found} for {scope}", f"{keyword} {needed}"),
                    BOX_WIDE_SHORTFALL_FIX,
                )
    return None


def _ssh_limits_refusal(
    context: ProvisionContext, setting: BoxWideSetting,
    current: str | None | CheckResult, wanted: str,
) -> CheckResult | None:
    """Read every shortfall that can be known before changing the drop-in."""

    assert context.site is not None
    reading = sshd_effective(context.host)
    if isinstance(reading, CheckResult):
        return _ssh_read_refusal(setting, reading, "the global configuration")
    rate_shortfall = ssh_range_rate_limit(reading, context.site.ssh_only_cidrs)
    if rate_shortfall is not None:
        return CheckResult(
            Disposition.UNFIXABLE,
            box_wide_shortfall(setting, f"{rate_shortfall} falls short", "failed-login penalties for every SSH-only range"),
            BOX_WIDE_SHORTFALL_FIX,
        )
    for reader, needed in (
        (ssh_range_precedence, f"{SSHD_RANGE_POLICY} holds the first Match block and the directory Include stands alone"),
        (ssh_range_allowgroups, f"AllowGroups under a Match block in {SSHD_RANGE_POLICY} alone"),
    ):
        problem = reader(context.host)
        if problem is not None:
            return CheckResult(
                Disposition.UNFIXABLE,
                box_wide_shortfall(setting, problem.reason, needed, source=str(problem.path)),
                BOX_WIDE_SHORTFALL_FIX,
            )
    if isinstance(current, CheckResult):
        return current
    if current == wanted:
        return _ssh_effective_refusal(context, setting)
    return None


def _command_status(host: Host, argv: list[str]) -> int:
    try:
        return host.run(argv).returncode
    except OSError:
        return 126


def _allow_rule(context: ProvisionContext, rule: _DesiredRule) -> None:
    status = _command_status(context.host, [
        "ufw", "allow", "proto", "tcp", "from", rule.source, "to", "any",
        "port", str(rule.port), "comment", UFW_TAG,
    ])
    if status != 0:
        raise StepFailure(f"ufw allow for {rule.key} on port {rule.port} failed (exit status {status})", _UFW_FIX)


def _delete_rule(context: ProvisionContext, number: int, port: int) -> None:
    status = _command_status(context.host, ["ufw", "--force", "delete", str(number)])
    if status != 0:
        raise StepFailure(f"ufw delete of rule {number} on port {port} failed (exit status {status})", _UFW_FIX)


def _active_rules(context: ProvisionContext) -> list[tuple[int, str, int]]:
    status = _ufw_rules(context)
    if status is None:
        raise StepFailure("ufw status could not be parsed", _UFW_FIX)
    if not status[0]:
        raise StepFailure("ufw status did not report active numbered rules", _UFW_FIX)
    return status[1]


def _deletions(
    context: ProvisionContext, current: list[tuple[int, str, int]], *, stale: bool, close_ranges: bool,
) -> list[tuple[int, str, int]]:
    stale_numbers = {number for number, _ in _rule_changes(context, current)[1]} if stale else set()
    return [
        rule for rule in sorted(current, reverse=True)
        if rule[0] in stale_numbers or (close_ranges and _range_allow_index(context, rule) is not None)
    ]


def _lan_allows_to_keep(
    context: ProvisionContext, current: list[tuple[int, str, int]], deleting: list[tuple[int, str, int]],
) -> list[_DesiredRule]:
    """Find missing LAN SSH allows covered by a departing SSH-only range's allow."""

    networks = [
        ipaddress.IPv4Network(rule[1]) for rule in deleting
        if _range_allow_index(context, rule) is not None
    ]
    if not networks:
        return []
    present = {(network, port) for _, network, port in current}
    keep = []
    for rule in _desired_rules(context):
        if rule.port != 22 or not rule.key.startswith("lan_cidrs[") or rule[:2] in present:
            continue
        lan = ipaddress.ip_network(rule.network)
        if isinstance(lan, ipaddress.IPv4Network) and any(lan.overlaps(network) for network in networks):
            keep.append(rule)
            present.add(rule[:2])
    return keep


def _delete_rules(
    context: ProvisionContext, current: list[tuple[int, str, int]], *, stale: bool, close_ranges: bool,
) -> list[tuple[int, str, int]]:
    deleting = _deletions(context, current, stale=stale, close_ranges=close_ranges)
    if any(_range_allow_index(context, rule) is not None for rule in deleting):
        for rule in _lan_allows_to_keep(context, current, deleting):
            _allow_rule(context, rule)
        # Inserting an allow can change the numbers of existing rules.
        current = _active_rules(context)
        deleting = _deletions(context, current, stale=stale, close_ranges=close_ranges)
        missing = _lan_allows_to_keep(context, current, deleting)
        if missing:
            raise StepFailure(f"ufw did not report port 22 for {missing[0].key} after adding its allow", _UFW_FIX)
    for number, _, port in deleting:
        _delete_rule(context, number, port)
    deleted = {number for number, _, _ in deleting}
    return [rule for rule in current if rule[0] not in deleted]


def _add_lan_and_https_rules(context: ProvisionContext, current: list[tuple[int, str, int]]) -> None:
    missing, _ = _rule_changes(context, current)
    for rule in missing:
        if not rule.key.startswith("ssh_only_cidrs["):
            _allow_rule(context, rule)


def _write_docker_block(context: ProvisionContext) -> None:
    assert context.site is not None
    block = _docker_user_block(context.site.lan_cidrs, context.site.https_only_cidrs)
    try:
        after_rules = context.host.read_text(AFTER_RULES)
    except FileNotFoundError:
        after_rules = ""
    except (OSError, UnicodeError) as exc:
        raise StepFailure(f"cannot read {AFTER_RULES}: {exc}", _DOCKER_FIX) from exc
    if _current_block(after_rules) != (block, False):
        context.host.write_text(AFTER_RULES, _with_block(after_rules, block), mode=0o640)


def _enable_ufw(context: ProvisionContext) -> None:
    context.host.run(["ufw", "default", "deny", "incoming"], check=True)
    context.host.run(["ufw", "--force", "enable"], check=True)


def _policy_networks(text: str | None) -> list[ipaddress.IPv4Network]:
    """The IPv4 ranges a previous drop-in names on its Match Address lines.

    The file may have been edited by hand, so an entry that does not parse names
    nothing: its LAN range then stays in the baseline, where a moved reading is
    the step's own refusal.
    """

    networks: list[ipaddress.IPv4Network] = []
    for line in (text or "").splitlines():
        match = _MATCH_ADDRESS.match(line)
        for entry in match[1].strip("\"").split(",") if match is not None else ():
            try:
                networks.append(ipaddress.IPv4Network(entry.strip(), strict=False))
            except ValueError:
                continue
    return networks


def _ssh_baseline(
    context: ProvisionContext, setting: BoxWideSetting, previous: str | None,
) -> dict[str, dict[str, list[str]]]:
    """Read the settings the drop-in must not move: the global ones, and each LAN range's.

    A LAN range the previous drop-in still names is leaving it on purpose, so its
    reading is expected to move and is not part of the baseline.
    """

    assert context.site is not None
    leaving = _policy_networks(previous)
    addresses: list[tuple[str, str | None]] = []
    for index, cidr in enumerate(context.site.lan_cidrs):
        network = ipaddress.ip_network(cidr)
        if isinstance(network, ipaddress.IPv4Network) and not any(network.overlaps(each) for each in leaving):
            addresses.append((f"lan_cidrs[{index}]", str(next(iter(network.hosts())))))
    addresses.append(("the global configuration", None))
    baseline = {}
    for scope, address in addresses:
        reading = sshd_effective(context.host, address=address)
        if isinstance(reading, CheckResult):
            refusal = _ssh_read_refusal(setting, reading, scope)
            raise StepFailure(f"{SSHD_RANGE_POLICY}: {refusal.detail}", refusal.fix)
        baseline[scope] = reading
    return baseline


def _set_ssh_policy(host: Host, text: str | None) -> None:
    try:
        if text is None:
            host.unlink(SSHD_RANGE_POLICY, missing_ok=True)
        else:
            host.write_text(SSHD_RANGE_POLICY, text, mode=0o644)
    except (OSError, UnicodeError):
        raise StepFailure(f"cannot converge {SSHD_RANGE_POLICY}", _SSH_POLICY_FIX) from None


def _reload_ssh(host: Host) -> bool:
    """Reload a running sshd; one confirmed inactive reads the files when it starts."""

    try:
        state = host.run(["systemctl", "is-active", "ssh"])
    except OSError:
        raise StepFailure("systemctl is-active ssh could not run", _SSH_RELOAD_FIX) from None
    reading = state.stdout.strip()
    if reading == "inactive":
        return False
    if state.returncode != 0 or reading != "active":
        # A failed query cannot show that the daemon is not running its old settings.
        raise StepFailure(
            f"systemctl is-active ssh read {reading or 'nothing'} (exit status {state.returncode})",
            _SSH_RELOAD_FIX,
        )
    status = _command_status(host, ["systemctl", "reload", "ssh"])
    if status != 0:
        raise StepFailure(f"systemctl reload ssh failed for {SSHD_RANGE_POLICY} (exit status {status})", _SSH_RELOAD_FIX)
    return True


def _test_and_reload_ssh(host: Host) -> bool:
    status = sshd_config_test(host)
    if status != 0:
        raise StepFailure(f"sshd -t refused {SSHD_RANGE_POLICY} (exit status {status})", SSHD_READ_FIX)
    return _reload_ssh(host)


def _converge_ssh_policy(
    context: ProvisionContext, setting: BoxWideSetting, previous: str | None, wanted: str | None,
) -> None:
    # An unchanged drop-in had its limits read by effect before any write, so
    # sshd has nothing new to test or reload.
    if previous == wanted:
        return
    baseline = _ssh_baseline(context, setting, previous) if wanted is not None else {}
    _set_ssh_policy(context.host, wanted)
    try:
        reloaded = _test_and_reload_ssh(context.host)
    except StepFailure:
        _set_ssh_policy(context.host, previous)
        raise
    if wanted is None:
        return
    refusal = _ssh_effective_refusal(context, setting)
    if refusal is not None:
        raise StepFailure(refusal.detail, refusal.fix)
    try:
        after = _ssh_baseline(context, setting, previous)
        for scope, reading in baseline.items():
            if reading != after[scope]:
                raise StepFailure(
                    box_wide_shortfall(
                        setting, f"changed effective settings for {scope}",
                        "the previous effective settings", source=str(SSHD_RANGE_POLICY),
                    ),
                    BOX_WIDE_SHORTFALL_FIX,
                )
    except StepFailure:
        _set_ssh_policy(context.host, previous)
        if reloaded:
            _reload_ssh(context.host)
        raise


def _open_ssh_ranges(
    context: ProvisionContext, setting: BoxWideSetting, current: list[tuple[int, str, int]], *, policy_current: bool,
) -> None:
    missing, _ = _rule_changes(context, current)
    opening = [rule for rule in missing if rule.key.startswith("ssh_only_cidrs[")]
    if opening and policy_current:
        # An interrupted run may have written the wanted file without reloading
        # sshd. Bring the daemon to that file before opening any missing allow.
        _test_and_reload_ssh(context.host)
        refusal = _ssh_effective_refusal(context, setting)
        if refusal is not None:
            raise StepFailure(refusal.detail, refusal.fix)
    for rule in opening:
        _allow_rule(context, rule)


class FirewallStep(Step):
    """Provision tagged UFW rules, SSH range limits, and GIDEON's Docker firewall chain."""

    name = "firewall"
    summary = "configure tagged UFW access from lan_cidrs, https_only_cidrs, and ssh_only_cidrs"
    needs_site = True
    settings = (BoxWideSetting("firewall default policy"), BoxWideSetting("SSH range limits"))

    def check(self, context: ProvisionContext) -> CheckResult:
        if context.site is None:
            return site_required()
        status = _ufw_rules(context)
        if status is None:
            return CheckResult(
                Disposition.UNFIXABLE,
                "ufw status could not be parsed",
                _UFW_FIX,
            )
        active, rules = status
        wanted_policy = ssh_range_policy_text(context.site.ssh_only_cidrs)
        current_policy: str | None | CheckResult = None
        if wanted_policy is not None:
            current_policy = _read_ssh_policy(context.host, wanted=wanted_policy)
            refusal = _ssh_limits_refusal(context, self.settings[1], current_policy, wanted_policy)
            if active and (current_policy != wanted_policy or refusal is not None):
                for rule in rules:
                    index = _range_allow_index(context, rule)
                    if index is not None:
                        detail = f"rule {rule[0]} on port 22 admits ssh_only_cidrs[{index}] while SSH range limits do not hold"
                        if refusal is not None:
                            detail += f". {refusal.detail}"
                        else:
                            detail += f". {SSHD_RANGE_POLICY} needs convergence"
                        return CheckResult(
                            Disposition.DRIFT,
                            detail,
                            refusal.fix if refusal is not None else _SSH_POLICY_FIX,
                        )
            if refusal is not None:
                return refusal
        if active:
            refusal = _policy_refusal(context, self.settings[0])
            if refusal is not None:
                return refusal
        else:
            return CheckResult(
                Disposition.DRIFT,
                "ufw is inactive, the installed default; GIDEON enables it with deny incoming and its tagged rules",
                _UFW_FIX,
            )
        missing, stale = _rule_changes(context, rules)
        if missing or stale:
            return CheckResult(Disposition.DRIFT, _changes_detail(missing, stale), _UFW_FIX)
        if wanted_policy is None:
            current_policy = _read_ssh_policy(context.host, wanted=wanted_policy)
        if isinstance(current_policy, CheckResult):
            return current_policy
        if current_policy != wanted_policy:
            if wanted_policy is None:
                detail = f"{SSHD_RANGE_POLICY} remains with ssh_only_cidrs empty"
            elif current_policy is None:
                detail = f"{SSHD_RANGE_POLICY} is missing"
            else:
                detail = f"{SSHD_RANGE_POLICY} differs from site.ssh_only_cidrs"
            return CheckResult(Disposition.DRIFT, detail, _SSH_POLICY_FIX)
        block = _docker_user_block(context.site.lan_cidrs, context.site.https_only_cidrs)
        try:
            after_rules = context.host.read_text(AFTER_RULES)
        except FileNotFoundError:
            return CheckResult(
                Disposition.DRIFT,
                f"GIDEON's firewall block in {AFTER_RULES} is missing",
                _DOCKER_FIX,
            )
        except (OSError, UnicodeError) as exc:
            return CheckResult(Disposition.UNFIXABLE, f"cannot read {AFTER_RULES}: {exc}", _DOCKER_FIX)
        current_block = _current_block(after_rules)
        if current_block is None:
            return CheckResult(
                Disposition.DRIFT,
                f"GIDEON's firewall block in {AFTER_RULES} is missing",
                _DOCKER_FIX,
            )
        if current_block[1]:
            return CheckResult(
                Disposition.DRIFT,
                f"GIDEON's firewall block in {AFTER_RULES} stands under the previous markers",
                _DOCKER_FIX,
            )
        if current_block[0] != block:
            return CheckResult(
                Disposition.DRIFT,
                f"GIDEON's firewall block in {AFTER_RULES} differs from site.lan_cidrs and site.https_only_cidrs",
                _DOCKER_FIX,
            )
        chain_rules = _iptables_rules(context, CHAIN)
        if chain_rules is None:
            return CheckResult(
                Disposition.UNFIXABLE,
                f"cannot read GIDEON's firewall chain {CHAIN}",
                _DOCKER_FIX,
            )
        if chain_rules != _docker_user_rules(context.site.lan_cidrs, context.site.https_only_cidrs):
            return CheckResult(
                Disposition.DRIFT,
                f"GIDEON's firewall chain {CHAIN} does not carry its rules",
                _DOCKER_FIX,
            )
        shared_rules = _iptables_rules(context, SHARED_CHAIN)
        if shared_rules is None:
            return CheckResult(
                Disposition.UNFIXABLE,
                f"cannot read {SHARED_CHAIN}",
                _DOCKER_FIX,
            )
        jumps = sum(line == _JUMP for line in shared_rules)
        if jumps == 0:
            return CheckResult(
                Disposition.DRIFT,
                f"the jump from {SHARED_CHAIN} into {CHAIN} is missing",
                _DOCKER_FIX,
            )
        if jumps > 1:
            return CheckResult(
                Disposition.DRIFT,
                f"the jump from {SHARED_CHAIN} into {CHAIN} is present more than once",
                _DOCKER_FIX,
            )
        if any(tagged(line) and line != _JUMP for line in shared_rules):
            return CheckResult(
                Disposition.DRIFT,
                f"GIDEON's previous rules remain in {SHARED_CHAIN}",
                _DOCKER_FIX,
            )
        try:
            unit_text = context.host.read_text(DOCKER_USER_UNIT)
        except FileNotFoundError:
            return CheckResult(
                Disposition.DRIFT,
                f"{DOCKER_USER_UNIT} is missing",
                _DOCKER_FIX,
            )
        except (OSError, UnicodeError) as exc:
            return CheckResult(
                Disposition.UNFIXABLE,
                f"cannot read {DOCKER_USER_UNIT}: {exc}",
                _DOCKER_FIX,
            )
        if unit_text != _DOCKER_USER_UNIT_TEXT:
            return CheckResult(
                Disposition.DRIFT,
                f"{DOCKER_USER_UNIT} differs from GIDEON's firewall jump unit",
                _DOCKER_FIX,
            )
        try:
            enabled = context.host.run(["systemctl", "is-enabled", DOCKER_USER_SERVICE])
        except OSError as exc:
            return CheckResult(
                Disposition.UNFIXABLE,
                f"cannot read whether {DOCKER_USER_UNIT} is enabled: {exc}",
                _DOCKER_FIX,
            )
        if enabled.returncode != 0:
            return CheckResult(
                Disposition.DRIFT,
                f"{DOCKER_USER_UNIT} is not enabled",
                _DOCKER_FIX,
            )
        return CheckResult(
            Disposition.CONVERGED,
            "tagged UFW rules, GIDEON's firewall chain, its jump, and its unit are current"
            + (", and SSH range limits hold" if wanted_policy is not None else ""),
            "",
        )

    def apply(self, context: ProvisionContext) -> None:
        if context.site is None:
            raise RuntimeError("site file is required by firewall")
        status = _ufw_rules(context)
        if status is None:
            raise StepFailure("ufw status could not be parsed", _UFW_FIX)
        active, current = status
        wanted_policy = ssh_range_policy_text(context.site.ssh_only_cidrs)
        previous_policy = _read_ssh_policy(context.host, wanted=wanted_policy)
        if wanted_policy is not None:
            refusal = _ssh_limits_refusal(context, self.settings[1], previous_policy, wanted_policy)
            if refusal is not None:
                if active:
                    _delete_rules(context, current, stale=False, close_ranges=True)
                raise StepFailure(refusal.detail, refusal.fix)
        if isinstance(previous_policy, CheckResult):
            raise StepFailure(previous_policy.detail, previous_policy.fix)
        manages_limits = previous_policy is not None or wanted_policy is not None
        close_ranges = wanted_policy is not None and previous_policy != wanted_policy
        if active:
            refusal = _policy_refusal(context, self.settings[0])
            if refusal is not None:
                if close_ranges:
                    _delete_rules(context, current, stale=False, close_ranges=True)
                raise StepFailure(refusal.detail, refusal.fix)
        else:
            guard(context, "enabling ufw")
        if not active and manages_limits:
            # Activate ufw with the LAN access in place so saved rules become visible.
            _add_lan_and_https_rules(context, current)
            _write_docker_block(context)
            _enable_ufw(context)
            current = _active_rules(context)

        current = _delete_rules(context, current, stale=True, close_ranges=close_ranges)
        if active or not manages_limits:
            _add_lan_and_https_rules(context, current)
            _write_docker_block(context)
            if not active:
                _enable_ufw(context)

        if manages_limits:
            _converge_ssh_policy(context, self.settings[1], previous_policy, wanted_policy)
            if wanted_policy is not None:
                _open_ssh_ranges(context, self.settings[1], current, policy_current=previous_policy == wanted_policy)
        _reload_firewall(context)


def _reload_firewall(context: ProvisionContext) -> None:
    # enable loads after.rules on activation; reload re-reads it when already active.
    context.host.run(["ufw", "reload"], check=True)
    try:
        unit_text = context.host.read_text(DOCKER_USER_UNIT)
    except FileNotFoundError:
        unit_text = None
    except (OSError, UnicodeError) as exc:
        raise StepFailure(f"cannot read {DOCKER_USER_UNIT}: {exc}", _DOCKER_FIX) from exc
    if unit_text != _DOCKER_USER_UNIT_TEXT:
        context.host.write_text(DOCKER_USER_UNIT, _DOCKER_USER_UNIT_TEXT, mode=0o644)
        context.host.run(["systemctl", "daemon-reload"], check=True)
    context.host.run(["systemctl", "enable", DOCKER_USER_SERVICE], check=True)
    # The unit is oneshot without RemainAfterExit, so start re-runs it and
    # restores a missing jump; the prune follows, so the previous rules keep
    # dropping until the jump is in.
    context.host.run(["systemctl", "start", DOCKER_USER_SERVICE], check=True)
    # By position, from the highest down: a delete by specification removes
    # the first identical rule, which for a duplicate jump is the kept one.
    result = context.host.run(["iptables", "-w", "-S", SHARED_CHAIN], check=True)
    shared_rules = [line for line in result.stdout.splitlines() if line.startswith("-A ")]
    keep_jump = False
    stale_positions: list[int] = []
    for position, line in enumerate(shared_rules, start=1):
        if line == _JUMP and not keep_jump:
            keep_jump = True
        elif tagged(line):
            stale_positions.append(position)
    for position in reversed(stale_positions):
        context.host.run(["iptables", "-w", "-D", SHARED_CHAIN, str(position)], check=True)


class WaitOnlineStep(Step):
    """Make network-online wait for any one managed link."""

    name = "wait-online"
    summary = "satisfy the boot-time network wait with any one link online"
    needs_site = False

    def check(self, context: ProvisionContext) -> CheckResult:
        try:
            current = context.host.read_text(WAIT_ONLINE_DROPIN)
        except FileNotFoundError:
            return CheckResult(
                Disposition.DRIFT,
                f"{WAIT_ONLINE_DROPIN} is missing",
                _WAIT_ONLINE_FIX,
            )
        except (OSError, UnicodeError) as exc:
            return CheckResult(
                Disposition.UNFIXABLE,
                f"cannot read {WAIT_ONLINE_DROPIN}: {exc}",
                _WAIT_ONLINE_FIX,
            )
        if current != _WAIT_ONLINE_TEXT:
            return CheckResult(
                Disposition.DRIFT,
                f"{WAIT_ONLINE_DROPIN} differs from the any-link wait configuration",
                _WAIT_ONLINE_FIX,
            )
        return CheckResult(
            Disposition.CONVERGED,
            f"{WAIT_ONLINE_DROPIN} has the any-link wait configuration",
            "",
        )

    def apply(self, context: ProvisionContext) -> None:
        context.host.mkdir(
            WAIT_ONLINE_DROPIN.parent,
            mode=0o755,
            parents=True,
            exist_ok=True,
        )
        context.host.write_text(WAIT_ONLINE_DROPIN, _WAIT_ONLINE_TEXT)
        context.host.run(["systemctl", "daemon-reload"], check=True)
        context.host.run(
            ["systemctl", "reset-failed", "systemd-networkd-wait-online.service"],
            check=True,
        )


class TimeSyncStep(Step):
    """Install chrony and synchronize from the site's AD domain."""

    name = "time-sync"
    summary = "configure chrony from the office domain controller name"
    needs_site = True

    def check(self, context: ProvisionContext) -> CheckResult:
        if context.site is None:
            return site_required()
        if not package_installed(context, "chrony"):
            return CheckResult(Disposition.DRIFT, "chrony is not installed", _CHRONY_FIX)
        expected = f"pool {context.site.auth.ldap.host} iburst maxsources 3\n"
        if not context.host.exists(CHRONY_SOURCES):
            return CheckResult(Disposition.DRIFT, f"{CHRONY_SOURCES} is missing", _CHRONY_FIX)
        try:
            current = context.host.read_text(CHRONY_SOURCES)
        except (OSError, UnicodeError) as exc:
            return CheckResult(Disposition.UNFIXABLE, f"cannot read {CHRONY_SOURCES}: {exc}", _CHRONY_FIX)
        if current != expected:
            return CheckResult(Disposition.DRIFT, f"{CHRONY_SOURCES} differs from the site domain", _CHRONY_FIX)
        enabled = context.host.run(["systemctl", "is-enabled", "chrony"])
        active = context.host.run(["systemctl", "is-active", "chrony"])
        if enabled.returncode != 0 or active.returncode != 0:
            return CheckResult(Disposition.DRIFT, "chrony is not enabled and active", _CHRONY_FIX)
        return CheckResult(Disposition.CONVERGED, "chrony is current and active", "")

    def apply(self, context: ProvisionContext) -> None:
        if context.site is None:
            raise RuntimeError("site file is required by time-sync")
        if not package_installed(context, "chrony"):
            apt_install(context, ["chrony"])
        expected = f"pool {context.site.auth.ldap.host} iburst maxsources 3\n"
        changed = True
        if context.host.exists(CHRONY_SOURCES):
            try:
                changed = context.host.read_text(CHRONY_SOURCES) != expected
            except (OSError, UnicodeError):
                changed = True
        context.host.mkdir(CHRONY_SOURCES.parent, mode=0o755, parents=True, exist_ok=True)
        context.host.write_text(CHRONY_SOURCES, expected)
        # Enable before reloading: chronyc can only talk to a running chronyd.
        context.host.run(["systemctl", "enable", "--now", "chrony"], check=True)
        if changed:
            context.host.run(["chronyc", "reload", "sources"], check=True)
