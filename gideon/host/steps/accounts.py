"""The host account steps and shared SSH policy and range-limit readers."""

import ipaddress
import os
import re
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from gideon.host.steps import (
    BOX_WIDE_SHORTFALL_FIX,
    BoxWideSetting,
    CheckResult,
    Disposition,
    ProvisionContext,
    Step,
    StepFailure,
    box_wide_shortfall,
)
from gideon.host.sysio import Host

_NOLOGIN_SHELLS = frozenset({"/usr/sbin/nologin", "/sbin/nologin"})
_CSA_FIX = (
    "Create at least two CSA accounts, grant each sudo access, install each "
    "CSA public key in ~/.ssh/authorized_keys, then re-run provision."
)
# sshd keeps the first value it reads; the installer's 50-cloud-init.conf
# restates the default, so this name must sort ahead of it.
SSHD_POLICY = Path("/etc/ssh/sshd_config.d/00-gideon-key-only.conf")
# This block must be the first Match block sshd reads.
SSHD_RANGE_POLICY = Path("/etc/ssh/sshd_config.d/00-gideon-ssh-only.conf")
_SSHD_POLICY_RETIRED = Path("/etc/ssh/sshd_config.d/99-gideon-key-only.conf")
_SSHD_POLICY_TEXT = "PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin no\n"
_SSHD_ROOT_VALUES = frozenset({"no", "yes", "prohibit-password", "without-password", "forced-commands-only"})
_SSHD_CONFIG = Path("/etc/ssh/sshd_config")
_SSHD_INCLUDE = str(SSHD_RANGE_POLICY.parent / "*.conf")
_SSHD_EFFECTIVE = ("sshd", "-T")
# Under socket activation /run/sshd, which sshd needs even for its checks, is
# absent from boot until the first connection starts the service.
SSHD_READ_FIX = (
    "Repair the sshd configuration (sshd -t names the error; if it names /run/sshd, "
    "run sudo systemctl start ssh), then re-run provision."
)
SSH_RELOAD_FIX = "Repair the ssh service so it can reload, then re-run provision."
_SSHD_DIRECTIVE = re.compile(
    r'^\s*(?:"([a-z]+)"|([a-z]+))(?=[\s=]|$)\s*=?\s*(.*)$', re.IGNORECASE
)


def ssh_range_policy_text(ranges: Sequence[str]) -> str | None:
    """Build the administrator-only Match block for canonical IPv4 ranges."""

    if not ranges:
        return None
    return (
        f"Match Address {','.join(ranges)}\n"
        "    PermitRootLogin no\n"
        "    AllowGroups sudo\n"
        "    PasswordAuthentication no\n"
        "    KbdInteractiveAuthentication no\n"
        "    AuthenticationMethods publickey\n"
    )


def _sshd_run(host: Host, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    try:
        return host.run(argv)
    except OSError:
        # Use the shell's failure status for a command that could not start.
        return subprocess.CompletedProcess(argv, 126, "", "")


def sshd_effective(
    host: Host, *, address: str | None = None
) -> dict[str, list[str]] | CheckResult:
    """Read effective settings globally or for an SSH connection from an address.

    Each keyword retains every printed value in order. On failure the refusal
    carries the exit status alone (126 if the command could not start), since
    sshd may quote a configuration line.
    """

    argv: tuple[str, ...] = _SSHD_EFFECTIVE
    if address is not None:
        argv = (*argv, "-C", f"addr={address},lport=22")
    result = _sshd_run(host, argv)
    if result.returncode != 0:
        return CheckResult(
            Disposition.UNFIXABLE,
            f"sshd -T could not report the effective settings (exit status {result.returncode})",
            SSHD_READ_FIX,
        )
    values: dict[str, list[str]] = {}
    for line in result.stdout.splitlines():
        fields = line.split(None, 1)
        if len(fields) == 2:
            values.setdefault(fields[0].lower(), []).append(fields[1].strip())
    return values


def ssh_range_shortfalls(settings: Mapping[str, list[str]]) -> list[tuple[str, str, str]]:
    """Return (keyword, found, needed) for each unmet range login limit."""

    needed = (
        ("permitrootlogin", "no"),
        ("allowgroups", "sudo"),
        ("passwordauthentication", "no"),
        ("kbdinteractiveauthentication", "no"),
        ("authenticationmethods", "publickey"),
        ("pubkeyauthentication", "yes"),
    )
    shortfalls = []
    for keyword, value in needed:
        found = settings.get(keyword, [])
        if found != [value]:
            shortfalls.append((keyword, " ".join(found) or "not set", value))
    return shortfalls


@dataclass(frozen=True, slots=True)
class SshdConfigProblem:
    """A file or directory preventing an SSH policy from holding."""

    path: Path
    reason: str


def _sshd_directives(text: str) -> Iterator[tuple[str, str]]:
    for line in text.splitlines():
        match = _SSHD_DIRECTIVE.match(line)
        if match is not None:
            yield (match[1] or match[2]).lower(), match[3].strip()


def _sshd_config_files(
    host: Host, *, include_range_policy: bool = False
) -> Iterator[tuple[Path, str] | SshdConfigProblem]:
    path = _SSHD_CONFIG
    try:
        yield path, host.read_text(path)
        path = SSHD_RANGE_POLICY.parent
        names = sorted(host.listdir(path), key=os.fsencode)
        for name in names:
            if name.startswith(".") or not name.endswith(".conf"):
                continue
            path = SSHD_RANGE_POLICY.parent / name
            if include_range_policy or path != SSHD_RANGE_POLICY:
                yield path, host.read_text(path)
    except (OSError, UnicodeError):
        yield SshdConfigProblem(path, "cannot read SSH configuration")


def _directory_include(keyword: str, arguments: str) -> bool:
    # The directory glob must be the sole argument, optionally quoted or
    # followed by a comment separated from the argument by whitespace.
    value = re.split(r"\s+#", arguments, maxsplit=1)[0].rstrip()
    return keyword == "include" and value in {
        _SSHD_INCLUDE, f'"{_SSHD_INCLUDE}"', f"'{_SSHD_INCLUDE}'",
    }


def _sshd_include_problem(
    path: Path, directives: Sequence[tuple[str, str]]
) -> SshdConfigProblem | None:
    if path == _SSHD_CONFIG:
        controls = [
            (keyword, arguments) for keyword, arguments in directives
            if keyword in {"include", "match"}
        ]
        if not controls or not _directory_include(*controls[0]):
            return SshdConfigProblem(
                path, f"the first Include or Match must include {_SSHD_INCLUDE} alone"
            )
        if any(keyword == "include" for keyword, _ in controls[1:]):
            return SshdConfigProblem(path, "an additional Include stands in the main configuration")
    elif any(keyword == "include" for keyword, _ in directives):
        return SshdConfigProblem(path, "an Include stands in a drop-in")
    return None


def ssh_range_precedence(host: Host) -> SshdConfigProblem | None:
    """Check that the range policy will be the first Match block sshd reads."""

    for entry in _sshd_config_files(host):
        if isinstance(entry, SshdConfigProblem):
            return entry
        path, text = entry
        directives = list(_sshd_directives(text))
        if path != _SSHD_CONFIG and os.fsencode(path.name) < os.fsencode(SSHD_RANGE_POLICY.name):
            first_control = next((keyword for keyword, _ in directives if keyword in {"include", "match"}), None)
            if first_control == "match":
                return SshdConfigProblem(path, f"a Match block sorts ahead of {SSHD_RANGE_POLICY.name}")
        problem = _sshd_include_problem(path, directives)
        if problem is not None:
            return problem
    return None


def ssh_range_allowgroups(host: Host) -> SshdConfigProblem | None:
    """Check that no other Match block can append to the range's allowed groups."""

    for entry in _sshd_config_files(host):
        if isinstance(entry, SshdConfigProblem):
            return entry
        path, text = entry
        matched = False
        for keyword, _ in _sshd_directives(text):
            if keyword == "match":
                matched = True
            elif keyword == "allowgroups" and matched:
                return SshdConfigProblem(path, "AllowGroups stands under a Match block")
    return None


def ssh_root_login_problem(host: Host) -> SshdConfigProblem | None:
    """Check the Include layout and root login restrictions in every Match block."""

    for entry in _sshd_config_files(host, include_range_policy=True):
        if isinstance(entry, SshdConfigProblem):
            return entry
        path, text = entry
        directives = list(_sshd_directives(text))
        problem = _sshd_include_problem(path, directives)
        if problem is not None:
            return problem
        matched = False
        for keyword, arguments in directives:
            if keyword == "match":
                matched = True
            elif keyword == "permitrootlogin" and matched:
                words = re.split(r"\s+#", arguments, maxsplit=1)[0].split()
                value = words[0] if words else ""
                if len(value) >= 2 and value[0] in {'"', "'"} and value[-1] == value[0]:
                    value = value[1:-1]
                if value != "no":
                    found = value if value in _SSHD_ROOT_VALUES else "an unrecognised value"
                    return SshdConfigProblem(path, f"PermitRootLogin {found} stands under a Match block")
    return None


def ssh_range_rate_limit(settings: Mapping[str, list[str]], ranges: Sequence[str]) -> str | None:
    """Return the global penalty setting that fails for canonical IPv4 ranges, if any."""

    penalties = settings.get("persourcepenalties", [])
    if len(penalties) != 1:
        return "persourcepenalties"
    fields = penalties[0].split()
    # A key the server refuses is never signed, so sshd charges that connection
    # under noauth; authfail covers a signed attempt that fails. Both must bite.
    for name in ("authfail", "noauth"):
        durations = [field.removeprefix(f"{name}:") for field in fields if field.startswith(f"{name}:")]
        try:
            if "no" in fields or len(durations) != 1 or int(durations[0]) <= 0:
                return "persourcepenalties"
        except ValueError:
            return "persourcepenalties"

    # Penalties must fall on one address, or one device's retries refuse the whole pool.
    blocks = settings.get("persourcenetblocksize", [])
    if len(blocks) != 1 or blocks[0].partition(":")[0] != "32":
        return "persourcenetblocksize"

    exemptions = settings.get("persourcepenaltyexemptlist", [])
    if exemptions == ["none"]:
        return None
    networks = [ipaddress.IPv4Network(cidr) for cidr in ranges]
    for value in exemptions:
        for entry in value.split(","):
            if any(character in entry for character in ("*", "?", "!")):
                return "persourcepenaltyexemptlist"
            try:
                exemption = ipaddress.ip_network(entry.strip())
            except ValueError:
                return "persourcepenaltyexemptlist"
            if isinstance(exemption, ipaddress.IPv4Network) and any(
                exemption.overlaps(network) for network in networks
            ):
                return "persourcepenaltyexemptlist"
    return None


def sshd_config_test(host: Host) -> int:
    """Return sshd -t's exit status (126 if it could not start)."""

    return _sshd_run(host, ("sshd", "-t")).returncode


def reload_ssh(host: Host, drop_in: Path) -> bool:
    """Reload a running sshd; one confirmed inactive reads the files when it starts."""

    # Ubuntu's unit is ssh; the sshd alias only resolves while enabled.
    try:
        state = host.run(["systemctl", "is-active", "ssh"])
    except OSError:
        raise StepFailure("systemctl is-active ssh could not run", SSH_RELOAD_FIX) from None
    reading = state.stdout.strip()
    if reading == "inactive":
        return False
    if state.returncode != 0 or reading != "active":
        # A failed query cannot show that the daemon is not running its old settings.
        raise StepFailure(
            f"systemctl is-active ssh read {reading or 'nothing'} (exit status {state.returncode})",
            SSH_RELOAD_FIX,
        )
    status = _sshd_run(host, ["systemctl", "reload", "ssh"]).returncode
    if status != 0:
        raise StepFailure(f"systemctl reload ssh failed for {drop_in} (exit status {status})", SSH_RELOAD_FIX)
    return True


def check_and_reload_ssh(host: Host, drop_in: Path) -> bool:
    """Run sshd -t, then reload a running sshd."""

    status = sshd_config_test(host)
    if status != 0:
        raise StepFailure(f"sshd -t refused {drop_in} (exit status {status})", SSHD_READ_FIX)
    return reload_ssh(host, drop_in)


@dataclass(frozen=True, slots=True)
class _SshLoginRule:
    password: str
    keyboard: str
    root: str


def _ssh_login_rule(context: ProvisionContext) -> _SshLoginRule | CheckResult:
    values = sshd_effective(context.host)
    if isinstance(values, CheckResult):
        return values
    password = values.get("passwordauthentication", [""])[-1]
    keyboard = values.get("kbdinteractiveauthentication", [""])[-1]
    root = values.get("permitrootlogin", [""])[-1]
    if password not in {"yes", "no"} or keyboard not in {"yes", "no"} or root not in _SSHD_ROOT_VALUES:
        return CheckResult(
            Disposition.UNFIXABLE,
            "sshd -T could not report the complete login rule",
            SSHD_READ_FIX,
        )
    return _SshLoginRule(password, keyboard, root)


def _command_failed(result: subprocess.CompletedProcess[str]) -> bool:
    return result.returncode != 0


def _passwd_record(output: str, account: str) -> tuple[str, int, str] | None:
    for line in output.splitlines():
        fields = line.split(":")
        if len(fields) >= 7 and fields[0] == account:
            try:
                uid = int(fields[2])
            except ValueError:
                return None
            return fields[5], uid, fields[6]
    return None


class ServiceUserStep(Step):
    """Ensure the system-owned gideon service account exists."""

    name = "service-user"
    summary = "ensure the gideon system user uses nologin"

    def check(self, context: ProvisionContext) -> CheckResult:
        result = context.host.run(["getent", "passwd", "gideon"])
        if _command_failed(result):
            return CheckResult(
                Disposition.DRIFT,
                "the gideon user does not exist",
                "Create the gideon system user, then re-run provision.",
            )
        record = _passwd_record(result.stdout, "gideon")
        if record is None:
            return CheckResult(
                Disposition.UNFIXABLE,
                "getent returned an invalid gideon passwd record",
                "Repair the gideon passwd record as a system user, then re-run provision.",
            )
        _, uid, shell = record
        if uid >= 1000 or shell not in _NOLOGIN_SHELLS:
            return CheckResult(
                Disposition.UNFIXABLE,
                f"gideon is not a system nologin user (uid {uid}, shell {shell!r})",
                "Recreate gideon as a system user with /usr/sbin/nologin, then re-run provision.",
            )
        return CheckResult(Disposition.CONVERGED, "gideon system user is current", "")

    def apply(self, context: ProvisionContext) -> None:
        context.host.run(
            [
                "useradd",
                "--system",
                "--shell",
                "/usr/sbin/nologin",
                "gideon",
            ],
            check=True,
        )


class CsaAccountsStep(Step):
    """Check CSA access and converge key-only SSH login with root login refused."""

    name = "csa-accounts"
    summary = "verify two CSA sudo accounts and enforce SSH key-only login and no root login"
    settings = (BoxWideSetting("SSH login rule"),)

    def _csa_accounts(self, context: ProvisionContext) -> tuple[bool, str]:
        group = context.host.run(["getent", "group", "sudo"])
        if _command_failed(group):
            return False, "the sudo group could not be read"
        members: list[str] = []
        for line in group.stdout.splitlines():
            fields = line.split(":")
            if len(fields) >= 4 and fields[0] == "sudo":
                members.extend(account for account in fields[3].split(",") if account)
        valid = 0
        for account in members:
            passwd = context.host.run(["getent", "passwd", account])
            if _command_failed(passwd):
                continue
            record = _passwd_record(passwd.stdout, account)
            if record is None:
                continue
            home, _, _ = record
            path = Path(home) / ".ssh" / "authorized_keys"
            try:
                context.host.read_text(path)
                keys = context.host.run(["ssh-keygen", "-l", "-f", str(path)])
            except (OSError, UnicodeError):
                continue
            if keys.returncode == 0 and any(
                re.match(r"^\d+\s+SHA256:\S+", line) for line in keys.stdout.splitlines()
            ):
                valid += 1
        if valid < 2:
            return False, f"only {valid} sudo account(s) have readable authorized_keys with a key ssh-keygen parses"
        return True, f"{valid} sudo accounts have readable authorized_keys with a key ssh-keygen parses"

    def check(self, context: ProvisionContext) -> CheckResult:
        accounts_ok, detail = self._csa_accounts(context)
        if not accounts_ok:
            return CheckResult(
                Disposition.UNFIXABLE, detail,
                _CSA_FIX + " A key counts only when ssh-keygen, from openssh-client, can read it.",
            )

        rule = _ssh_login_rule(context)
        if isinstance(rule, CheckResult):
            return rule
        if rule.root in {"yes", "forced-commands-only"}:
            return CheckResult(
                Disposition.UNFIXABLE,
                box_wide_shortfall(self.settings[0], f"PermitRootLogin {rule.root}", "PermitRootLogin no"),
                BOX_WIDE_SHORTFALL_FIX,
            )
        problem = ssh_root_login_problem(context.host)
        if problem is not None:
            return CheckResult(
                Disposition.UNFIXABLE,
                box_wide_shortfall(
                    self.settings[0], problem.reason, "PermitRootLogin no for every source", source=str(problem.path)
                ),
                BOX_WIDE_SHORTFALL_FIX,
            )
        present = context.host.exists(SSHD_POLICY)
        retired = context.host.exists(_SSHD_POLICY_RETIRED)
        current = None
        if present:
            try:
                current = context.host.read_text(SSHD_POLICY)
            except (OSError, UnicodeError) as exc:
                return CheckResult(
                    Disposition.UNFIXABLE,
                    f"cannot read {SSHD_POLICY}: {exc}",
                    f"Correct access to {SSHD_POLICY}, then re-run provision.",
                )
        found = " and ".join(
            f"{keyword} {value}" for keyword, value in (
                ("PasswordAuthentication", rule.password),
                ("KbdInteractiveAuthentication", rule.keyboard),
                ("PermitRootLogin", rule.root),
            ) if value != "no"
        )
        if not found:
            if current == _SSHD_POLICY_TEXT and not retired:
                return CheckResult(
                    Disposition.CONVERGED,
                    f"{SSHD_POLICY} is current and key-only login and no root login are in effect; {detail}",
                    "",
                )
            if not present and not retired:
                return CheckResult(
                    Disposition.CONVERGED,
                    f"key-only login and no root login are in effect, set outside GIDEON's drop-in; {detail}",
                    "",
                )
            if not present:
                state = "at its retired name"
            elif current != _SSHD_POLICY_TEXT:
                state = "stale"
            else:
                state = "current beside its retired file"
            return CheckResult(
                Disposition.DRIFT,
                f"GIDEON's drop-in is {state}; key-only login and no root login are in effect; {detail}",
                f"Run provision, which writes {SSHD_POLICY}.",
            )
        if current == _SSHD_POLICY_TEXT:
            return CheckResult(
                Disposition.UNFIXABLE,
                box_wide_shortfall(
                    self.settings[0], found, "no for all three", source=f"a file ahead of {SSHD_POLICY}"
                ),
                BOX_WIDE_SHORTFALL_FIX,
            )
        return CheckResult(
            Disposition.DRIFT,
            f"{found}, the installed default; GIDEON sets key-only login and no root login; {detail}",
            f"Run provision, which writes {SSHD_POLICY} and reloads ssh.",
        )

    def apply(self, context: ProvisionContext) -> None:
        reading = self.check(context)
        if reading.disposition is Disposition.UNFIXABLE:
            raise StepFailure(reading.detail, reading.fix)
        if reading.disposition is Disposition.CONVERGED:
            return
        host = context.host
        try:
            previous = host.read_text(SSHD_POLICY) if host.exists(SSHD_POLICY) else None
        except (OSError, UnicodeError) as exc:
            raise StepFailure(
                f"cannot read {SSHD_POLICY}: {exc}",
                f"Correct access to {SSHD_POLICY}, then re-run provision.",
            ) from exc
        try:
            host.write_text(SSHD_POLICY, _SSHD_POLICY_TEXT)
        except (OSError, UnicodeError):
            raise StepFailure(
                f"cannot write {SSHD_POLICY}",
                f"Correct access to {SSHD_POLICY}, then re-run provision.",
            ) from None
        try:
            check_and_reload_ssh(host, SSHD_POLICY)
        except StepFailure:
            try:
                if previous is None:
                    host.unlink(SSHD_POLICY, missing_ok=True)
                else:
                    host.write_text(SSHD_POLICY, previous)
            except (OSError, UnicodeError):
                raise StepFailure(
                    f"cannot restore {SSHD_POLICY}",
                    f"Restore {SSHD_POLICY} to its previous text or absence, then re-run provision.",
                ) from None
            raise
        if host.exists(_SSHD_POLICY_RETIRED):
            host.unlink(_SSHD_POLICY_RETIRED, missing_ok=True)
