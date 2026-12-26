"""Render and write the office settings runbook from the release defaults."""

from collections.abc import Sequence
from pathlib import Path

from gideon.host import officesettings, report
from gideon.host.officesettings import FixedSetting, SiteSetting
from gideon.host.site import FieldSpec
from gideon.host.sysio import Host, RealHost


def _default(spec: FieldSpec) -> str:
    if spec.required:
        return "required, no default"
    if spec.derived:
        return "derived from `auth.ldap.host`"
    if spec.default is None:
        return "none"
    return f"`{_yaml_value(spec.default)}`"


def _yaml_value(value: object) -> str:
    """Spell a default as the commented example site file writes it."""
    if isinstance(value, list):
        return "[" + ", ".join(_yaml_value(item) for item in value) + "]"
    if value == "":
        return '""'
    return str(value)


def _site_section(setting: SiteSetting) -> str:
    spec = setting.spec
    entry = setting.entry
    lines = [
        f"### {entry.label}",
        f"`{spec.path}` — {entry.description}",
        entry.trade_off,
        f"Default: {_default(spec)}.",
    ]
    if spec.allowed_values:
        values = ", ".join(f"`{value}`" for value in spec.allowed_values)
        lines.append(f"Allowed values: {values}.")
    if spec.office_value:
        lines.append("No dashboard shows this value; at most one shows how many are set.")
    if entry.by_hand:
        lines.append(entry.by_hand)
    lines.append("After editing, run these commands in order:")
    lines.append("\n".join(f"{index}. `{cmd}`" for index, cmd in enumerate(setting.follow_ups, 1)))
    return "\n\n".join(lines)


def render(
    adjustable: Sequence[SiteSetting] | None = None,
    fixed: Sequence[FixedSetting] | None = None,
) -> str:
    """Draw the settings page from the two office settings views."""
    if adjustable is None:
        adjustable = officesettings.adjustable_settings()
    if fixed is None:
        fixed = officesettings.fixed_settings()

    sections = [
        "# Office settings",
        "This page lists the settings for this release. GIDEON generates it from "
        "the release. Do not edit it by hand.",
        "## 1. Policies an office may adjust",
    ]
    sections.extend(_site_section(item) for item in adjustable if item.entry.kind == "policy")
    sections.append("## 2. Facts about the office")
    sections.extend(_site_section(item) for item in adjustable if item.entry.kind == "fact")
    sections.append("## 3. Settings this release fixes")
    for item in fixed:
        value = f"`{item.value}`" if item.home_path == officesettings.SITE_HOME else item.value
        sections.append(f"### {item.label}\n\nValue: {value}. {item.reason}")
    sections.extend([
        "## 4. Changing a setting",
        "Edit `/etc/gideon/site.yaml` on the server. Before applying the change, "
        f"run `{report.command('render --diff', force_installed=True)}` to see which "
        "services the server will recreate. "
        "Run the commands listed under the setting in the order shown. "
        "If a command refuses the change, it prints the fix.",
    ])
    return "\n\n".join(sections) + "\n"


def write_page(path: Path | None = None, *, host: Host | None = None) -> Path:
    """Write the runbook and return its path."""
    target = path or Path(__file__).parents[2] / "docs/runbooks/settings.md"
    (host or RealHost()).write_text(target, render())
    return target


if __name__ == "__main__":
    write_page()
