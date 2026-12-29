"""Pure systemd service and timer artifacts."""

from collections.abc import Mapping
from datetime import time
from pathlib import Path
from string import Template
from typing import Final

from gideon.host.render import Artifact, RenderInputs

NIGHTLY_SERVICE_UNIT: Final = "gideon-eval-nightly.service"
DRILL_SERVICE_UNIT: Final = "gideon-backup-drill.service"

_SERVICE_TEMPLATE = "systemd/gideon-users-reconcile.service.tmpl"
_TIMER_TEMPLATE = "systemd/gideon-users-reconcile.timer.tmpl"
_BACKUP_SERVICE_TEMPLATE = "systemd/gideon-backup.service.tmpl"
_BACKUP_TIMER_TEMPLATE = "systemd/gideon-backup.timer.tmpl"
_DRILL_SERVICE_TEMPLATE = f"systemd/{DRILL_SERVICE_UNIT}.tmpl"
_DRILL_TIMER_TEMPLATE = "systemd/gideon-backup-drill.timer.tmpl"
_VERIFY_SERVICE_TEMPLATE = "systemd/gideon-backup-verify.service.tmpl"
_VERIFY_TIMER_TEMPLATE = "systemd/gideon-backup-verify.timer.tmpl"
_NIGHTLY_SERVICE_TEMPLATE = f"systemd/{NIGHTLY_SERVICE_UNIT}.tmpl"
_NIGHTLY_TIMER_TEMPLATE = "systemd/gideon-eval-nightly.timer.tmpl"
_WEEKLY_SERVICE_TEMPLATE = "systemd/gideon-eval-weekly.service.tmpl"
_WEEKLY_TIMER_TEMPLATE = "systemd/gideon-eval-weekly.timer.tmpl"
_PROPOSALS_TALLY_SERVICE_TEMPLATE = "systemd/gideon-proposals-tally.service.tmpl"
_PROPOSALS_TALLY_TIMER_TEMPLATE = "systemd/gideon-proposals-tally.timer.tmpl"
_UPSTREAM_WATCH_SERVICE_TEMPLATE = "systemd/gideon-upstream-watch.service.tmpl"
_UPSTREAM_WATCH_TIMER_TEMPLATE = "systemd/gideon-upstream-watch.timer.tmpl"
_ARCHIVE_PUSH_SERVICE_TEMPLATE = "systemd/gideon-archive-push.service.tmpl"
_ARCHIVE_PUSH_TIMER_TEMPLATE = "systemd/gideon-archive-push.timer.tmpl"
_RETENTION_SWEEP_SERVICE_TEMPLATE = "systemd/gideon-retention-sweep.service.tmpl"
_RETENTION_SWEEP_TIMER_TEMPLATE = "systemd/gideon-retention-sweep.timer.tmpl"
_ANNOUNCEMENTS_SYNC_SERVICE_TEMPLATE = "systemd/gideon-announcements-sync.service.tmpl"
_ANNOUNCEMENTS_SYNC_TIMER_TEMPLATE = "systemd/gideon-announcements-sync.timer.tmpl"
_ATTENTION_COUNT_SERVICE_TEMPLATE = "systemd/gideon-attention-count.service.tmpl"
_ATTENTION_COUNT_TIMER_TEMPLATE = "systemd/gideon-attention-count.timer.tmpl"
_MATTERS_SWITCH_SERVICE_TEMPLATE = "systemd/gideon-matters-switch.service.tmpl"
_MATTERS_SWITCH_TIMER_TEMPLATE = "systemd/gideon-matters-switch.timer.tmpl"

RECONCILE_CALENDAR: Final = "*-*-* 03:00:00"
BACKUP_CALENDAR: Final = "*-*-* 01:00:00"
# Exempt operational starting value: six hours for the run, push, and prune
# to its deadline; the budget backup.py's prune deadline reads.
BACKUP_TIMEOUT_START_SECONDS: Final = 21600
VERIFY_ALL_CALENDAR: Final = "Sat *-01,04,07,10-8..14 04:00:00"
# E62's starting value. The former 21:00 start marked the end of the cotenant's
# reserved engine hours, a split since withdrawn. The readings below decide
# nothing. The first night of the eight suites, 2026-12-10:
# general-smoke 9 minutes, guardrails 5 h 40 min, three Research suites 46, 47,
# and 43 minutes, the fourth stopped at 06:00 after 59, research-qa-existence
# and judgments not reached, span grounding's judge calls the night's
# overrun. The Legal door's three guardrail families, 2026-12-12 at width 4
# with Legal thinking off: 276 turns in 19 minutes against the 84 the width-4
# projection estimated, moving its 01:55 end to about 00:50. The ten nights
# of 2026-12-11 to 12-20 at width 4 ran 3 h 06 min to 3 h 27 min.
# On 2026-12-20 planted-instructions ran 56 full turns at width 4 in 57 s,
# adding about a minute to the measured night.
# The 01:00 backup shares the disk and not the engine; at a 22:00 start,
# those measured durations put the night's end at 01:06 to 01:27.
NIGHTLY_CALENDAR: Final = "*-*-* 22:00:00"
# E65's starting value. Leave room after the first-Saturday restore drill's
# 04:00 start and its two-hour wait for the engine.
WEEKLY_CALENDAR: Final = "Sat *-*-* 07:00:00"
# After the quiet window's 06:00 close, so Monday's message reads that morning's count.
PROPOSALS_TALLY_CALENDAR: Final = "*-*-* 07:00:00"
# Before the 07:00 tally, so a dump seen Monday morning reaches that morning's nudge.
UPSTREAM_WATCH_CALENDAR: Final = "Mon *-*-* 06:30:00"
# Before the upstream watch and tally, after the usual daily backup push.
ARCHIVE_PUSH_CALENDAR: Final = "Mon *-*-* 05:00:00"
# Exempt operational starting value: a 102 GiB copy took 2 h 18 min at
# 7 to 21 MiB/s; six hours leave room for a new snapshot and model revision.
ARCHIVE_PUSH_TIMEOUT_START_SECONDS: Final = 21600
# The nightly expiry hour; it shares the hour with the cotenant's backup,
# which it does not contend with: a few dozen HTTP calls, no engine.
RETENTION_SWEEP_CALENDAR: Final = "*-*-* 02:00:00"
# Exempt operational starting value: four calls per chat for 300 chats at the
# client's 15-second bound, with an hour for listings, feedback, and audit writes.
RETENTION_SWEEP_TIMEOUT_START_SECONDS: Final = 21600
# Exempt operational starting value: check every minute so window changes and
# stale banners are picked up at the next firing.
ANNOUNCEMENTS_SYNC_CALENDAR: Final = "*-*-* *:*:00"
# Exempt operational starting value: allow the frontend read, write, and
# read-back at their request bounds, and stop a stalled run before the next minute.
ANNOUNCEMENTS_SYNC_TIMEOUT_START_SECONDS: Final = 50
# Exempt operational starting value: refresh the count at the start of each minute.
ATTENTION_COUNT_CALENDAR: Final = "*-*-* *:*:00"
# Exempt operational starting value: allow the Grafana read and file replacement
# while ending a stalled run before the next firing.
ATTENTION_COUNT_TIMEOUT_START_SECONDS: Final = 45
# Exempt operational starting value: check each minute so a finished fill can switch promptly.
MATTERS_SWITCH_CALENDAR: Final = "*-*-* *:*:00"
# Exempt operational starting value: allow a full matters census until measured on the host.
MATTERS_SWITCH_TIMEOUT_START_SECONDS: Final = 900
# Exempt mechanics: allow a minute for systemd to stop a timed-out check and release its flock.
MATTERS_LOCK_WAIT_SECONDS: Final = MATTERS_SWITCH_TIMEOUT_START_SECONDS + 60
# The evaluation set's slices directory, copied across the render boundary and held equal by test.
NIGHTLY_SET_SLICES: Final = Path("eval/sets/eval-v1/slices")
# One undashed command runs the suites in order, so a stop's SIGTERM ends the unit.
# judgments is last: it gates nothing and passes when its turns succeed, so the
# unit's exit, its last suite's, stays zero behind a red Research gate and the
# challenger line still runs; the nightly rules, which read rows, page the gate.
# pipe-last-mile follows the other two frontend suites and precedes the Research
# slices, so a night that overruns still reads the Legal chat's stored answers.
# guardrails-legal follows it and precedes the Research slices, so an overrun
# cuts a Research suite before the guardrail families at the Legal door.
# planted-instructions follows guardrails-legal so an overrun cuts a Research
# suite first. It reads no generation, so it runs and the rules expect its row
# even on a box with no live generation.
NIGHTLY_SUITES: Final = (
    "general-smoke",
    "guardrails",
    "pipe-last-mile",
    "guardrails-legal",
    "planted-instructions",
    "research-qa-lookup",
    "research-qa-unanswerable",
    "research-qa-section-attribution",
    "research-qa-treatment",
    "research-qa-existence",
    "judgments",
)
# The suites whose run reads a generation: the slice registry's stores surface,
# copied because the render imports nothing from the evaluation package, and
# held equal by test. On a box with no live generation each skips and pages none.
NIGHTLY_GENERATION_SUITES: Final = frozenset({
    "pipe-last-mile",
    "guardrails-legal",
    "research-qa-lookup",
    "research-qa-unanswerable",
    "research-qa-section-attribution",
    "research-qa-treatment",
    "research-qa-existence",
    "judgments",
})
# The build box's challenger is last: `-` keeps a failed pair off the unit's verdict.
NIGHTLY_CHALLENGER_COMMAND: Final = "eval run --challenger --stack ci --kind nightly"
# Nine hours, 22:00 to 06:00 plus the last judge readings and one turn's bound:
# a backstop the command's own 06:00 deadline is meant to make unreachable.
NIGHTLY_TIMEOUT_START_SECONDS: Final = 32400
# exempt: sixteen hours from 07:00 to the nightly's start plus the last judge
# readings and one turn's bound. The command's deadline should stop it first.
WEEKLY_TIMEOUT_START_SECONDS: Final = 57600

# exempt: allow the drill's 04:00 start to wait for the 06:00 quiet-window close.
DRILL_ENGINE_WAIT_SECONDS: Final = 7200
# exempt: budget two hours for the restore and checks, two for the engine wait,
# one for starting the stores, putting back the indexes, and serving a turn, and
# four for the protected pass, which took 2.7 hours at its first reading, its
# whole-snapshot fetch from the target most of that.
DRILL_TIMEOUT_START_SECONDS: Final = 32400

# Use the drill's hour in the quiet window. Skip missed firings so a restart
# during office hours does not start a drill while the engine serves users.
DRILL_RETRY_TIME: Final = time(4)
DRILL_RETRY_CALENDAR: Final = f"*-*-* {DRILL_RETRY_TIME.isoformat()}"
# The service reads the record and queues a job. The drill has its own bound.
DRILL_RETRY_TIMEOUT_START_SECONDS: Final = 60

DRILL_CALENDAR: Final[Mapping[str, str]] = {
    "1w": "Sat *-*-* 04:00:00",
    "2w": "Sat *-*-1..7,15..21 04:00:00",
    "1m": "Sat *-*-1..7 04:00:00",
    "3m": "Sat *-01,04,07,10-1..7 04:00:00",
    "6m": "Sat *-01,07-1..7 04:00:00",
    "1y": "Sat *-01-1..7 04:00:00",
}


def nightly_suites(inputs: RenderInputs) -> tuple[str, ...]:
    """Keep the nightly order over the suites shipped by this release tree."""

    shipped = inputs.shipped_slices
    if shipped is None:
        return NIGHTLY_SUITES
    return tuple(suite for suite in NIGHTLY_SUITES if suite in shipped)


def _calendar_with_zone(calendar: str, inputs: RenderInputs) -> str:
    return f"{calendar} {inputs.site.office.timezone}"


class _SystemdArtifact(Artifact):
    """Shared template expansion for a rendered systemd unit."""

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        if not inputs.checkout:
            raise ValueError(
                "Render input checkout is empty; the systemd unit needs the "
                "release checkout's absolute path. Re-run render with a checkout."
            )
        return {"checkout": inputs.checkout}

    def emit(self, inputs: RenderInputs) -> str:
        try:
            source = inputs.templates[self.template_paths[0]]
        except KeyError as exc:
            raise ValueError(
                f"Render template {self.template_paths[0]} is missing."
            ) from exc
        try:
            return Template(source).substitute(self._substitutions(inputs))
        except KeyError as exc:
            placeholder = exc.args[0] if exc.args else "unknown"
            raise ValueError(
                f"Render template {self.template_paths[0]} has an unfilled "
                f"placeholder: {placeholder}."
            ) from exc


class ReconcileServiceArtifact(_SystemdArtifact):
    """Render the oneshot service used by the nightly timer."""

    name = "gideon-users-reconcile-service"
    relative_path = "systemd/gideon-users-reconcile.service"
    template_paths = (_SERVICE_TEMPLATE,)


class ReconcileTimerArtifact(_SystemdArtifact):
    """Render the persistent 03:00 reconcile timer."""

    name = "gideon-users-reconcile-timer"
    relative_path = "systemd/gideon-users-reconcile.timer"
    template_paths = (_TIMER_TEMPLATE,)

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["calendar"] = _calendar_with_zone(RECONCILE_CALENDAR, inputs)
        return substitutions


class BackupServiceArtifact(_SystemdArtifact):
    """Render the daily backup and off-box push service."""

    name = "gideon-backup-service"
    relative_path = "systemd/gideon-backup.service"
    template_paths = (_BACKUP_SERVICE_TEMPLATE,)

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["timeout_start_seconds"] = str(BACKUP_TIMEOUT_START_SECONDS)
        return substitutions


class BackupTimerArtifact(_SystemdArtifact):
    """Render the persistent daily backup timer."""

    name = "gideon-backup-timer"
    relative_path = "systemd/gideon-backup.timer"
    template_paths = (_BACKUP_TIMER_TEMPLATE,)

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["calendar"] = _calendar_with_zone(BACKUP_CALENDAR, inputs)
        return substitutions


class DrillServiceArtifact(_SystemdArtifact):
    """Render the backup restore-drill service."""

    name = "gideon-backup-drill-service"
    relative_path = f"systemd/{DRILL_SERVICE_UNIT}"
    template_paths = (_DRILL_SERVICE_TEMPLATE,)

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["timeout_start_seconds"] = str(DRILL_TIMEOUT_START_SECONDS)
        return substitutions


class DrillTimerArtifact(_SystemdArtifact):
    """Render the persistent restore-drill timer for the site's cadence."""

    name = "gideon-backup-drill-timer"
    relative_path = "systemd/gideon-backup-drill.timer"
    template_paths = (_DRILL_TIMER_TEMPLATE,)

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        try:
            calendar = DRILL_CALENDAR[inputs.site.backup.drill_interval]
        except KeyError as exc:
            raise ValueError(
                "Render input backup.drill_interval is unsupported. "
                "Correct backup.drill_interval, then re-run render."
            ) from exc
        substitutions["calendar"] = _calendar_with_zone(calendar, inputs)
        return substitutions


class DrillRetryServiceArtifact(_SystemdArtifact):
    """Render the service that queues a drill after an engine-lock refusal."""

    name = "gideon-backup-drill-retry-service"
    relative_path = "systemd/gideon-backup-drill-retry.service"
    template_paths = (f"{relative_path}.tmpl",)

    def applies(self, inputs: RenderInputs) -> bool:
        return not inputs.no_gpu

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["timeout_start_seconds"] = str(DRILL_RETRY_TIMEOUT_START_SECONDS)
        return substitutions


class DrillRetryTimerArtifact(_SystemdArtifact):
    """Render the daily drill retry timer in office time."""

    name = "gideon-backup-drill-retry-timer"
    relative_path = "systemd/gideon-backup-drill-retry.timer"
    template_paths = (f"{relative_path}.tmpl",)

    def applies(self, inputs: RenderInputs) -> bool:
        return not inputs.no_gpu

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["calendar"] = _calendar_with_zone(DRILL_RETRY_CALENDAR, inputs)
        return substitutions


class VerifyServiceArtifact(_SystemdArtifact):
    """Render the quarterly full-backup verification service."""

    name = "gideon-backup-verify-service"
    relative_path = "systemd/gideon-backup-verify.service"
    template_paths = (_VERIFY_SERVICE_TEMPLATE,)

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["timeout_start_seconds"] = str(BACKUP_TIMEOUT_START_SECONDS)
        return substitutions


class VerifyTimerArtifact(_SystemdArtifact):
    """Render the persistent quarterly full-backup verification timer."""

    name = "gideon-backup-verify-timer"
    relative_path = "systemd/gideon-backup-verify.timer"
    template_paths = (_VERIFY_TIMER_TEMPLATE,)

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["calendar"] = _calendar_with_zone(VERIFY_ALL_CALENDAR, inputs)
        return substitutions


class NightlyServiceArtifact(_SystemdArtifact):
    """Render the suites in one undashed command, then the build box's challenger."""

    name = "gideon-eval-nightly-service"
    relative_path = f"systemd/{NIGHTLY_SERVICE_UNIT}"
    template_paths = (_NIGHTLY_SERVICE_TEMPLATE,)

    def applies(self, inputs: RenderInputs) -> bool:
        """Omit the service on no-GPU hosts, where its suites would refuse."""

        return not inputs.no_gpu

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["suite_flags"] = "".join(f" --slice {name}" for name in nightly_suites(inputs))
        substitutions["challenger_line"] = (
            f"ExecStart=-/usr/bin/python3 -m gideon {NIGHTLY_CHALLENGER_COMMAND}\n"
            if inputs.build_box
            else ""
        )
        substitutions["timeout_start_seconds"] = str(NIGHTLY_TIMEOUT_START_SECONDS)
        return substitutions


class NightlyTimerArtifact(_SystemdArtifact):
    """Render the office-zoned nightly timer for the eval suites."""

    name = "gideon-eval-nightly-timer"
    relative_path = "systemd/gideon-eval-nightly.timer"
    template_paths = (_NIGHTLY_TIMER_TEMPLATE,)

    def applies(self, inputs: RenderInputs) -> bool:
        """Omit the timer on no-GPU hosts so it never starts a refusing service."""

        return not inputs.no_gpu

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["calendar"] = _calendar_with_zone(NIGHTLY_CALENDAR, inputs)
        return substitutions


class WeeklyServiceArtifact(_SystemdArtifact):
    """Render the weekly eval list as one command."""

    name = "gideon-eval-weekly-service"
    relative_path = "systemd/gideon-eval-weekly.service"
    template_paths = (_WEEKLY_SERVICE_TEMPLATE,)

    def applies(self, inputs: RenderInputs) -> bool:
        """The weekly eval list needs an engine."""

        return not inputs.no_gpu

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["timeout_start_seconds"] = str(WEEKLY_TIMEOUT_START_SECONDS)
        return substitutions


class WeeklyTimerArtifact(_SystemdArtifact):
    """Render the office-zoned Saturday timer for the weekly eval list."""

    name = "gideon-eval-weekly-timer"
    relative_path = "systemd/gideon-eval-weekly.timer"
    template_paths = (_WEEKLY_TIMER_TEMPLATE,)

    def applies(self, inputs: RenderInputs) -> bool:
        """The timer needs the weekly eval service on a GPU host."""

        return not inputs.no_gpu

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["calendar"] = _calendar_with_zone(WEEKLY_CALENDAR, inputs)
        return substitutions


class ProposalsTallyServiceArtifact(_SystemdArtifact):
    """Render the daily proposals tally service on every host."""

    name = "gideon-proposals-tally-service"
    relative_path = "systemd/gideon-proposals-tally.service"
    template_paths = (_PROPOSALS_TALLY_SERVICE_TEMPLATE,)


class ProposalsTallyTimerArtifact(_SystemdArtifact):
    """Render the persistent office-zoned proposals tally timer."""

    name = "gideon-proposals-tally-timer"
    relative_path = "systemd/gideon-proposals-tally.timer"
    template_paths = (_PROPOSALS_TALLY_TIMER_TEMPLATE,)

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["calendar"] = _calendar_with_zone(PROPOSALS_TALLY_CALENDAR, inputs)
        return substitutions


class UpstreamWatchServiceArtifact(_SystemdArtifact):
    """Render the weekly upstream observation service on every host."""

    name = "gideon-upstream-watch-service"
    relative_path = "systemd/gideon-upstream-watch.service"
    template_paths = (_UPSTREAM_WATCH_SERVICE_TEMPLATE,)


class UpstreamWatchTimerArtifact(_SystemdArtifact):
    """Render the persistent office-zoned upstream watch timer."""

    name = "gideon-upstream-watch-timer"
    relative_path = "systemd/gideon-upstream-watch.timer"
    template_paths = (_UPSTREAM_WATCH_TIMER_TEMPLATE,)

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["calendar"] = _calendar_with_zone(UPSTREAM_WATCH_CALENDAR, inputs)
        return substitutions


class ArchivePushServiceArtifact(_SystemdArtifact):
    """Render the build box's source-archive push service."""

    name = "gideon-archive-push-service"
    relative_path = "systemd/gideon-archive-push.service"
    template_paths = (_ARCHIVE_PUSH_SERVICE_TEMPLATE,)

    def applies(self, inputs: RenderInputs) -> bool:
        return inputs.build_box

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["timeout_start_seconds"] = str(ARCHIVE_PUSH_TIMEOUT_START_SECONDS)
        return substitutions


class ArchivePushTimerArtifact(_SystemdArtifact):
    """Render the build box's persistent office-zoned archive push timer."""

    name = "gideon-archive-push-timer"
    relative_path = "systemd/gideon-archive-push.timer"
    template_paths = (_ARCHIVE_PUSH_TIMER_TEMPLATE,)

    def applies(self, inputs: RenderInputs) -> bool:
        return inputs.build_box

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["calendar"] = _calendar_with_zone(ARCHIVE_PUSH_CALENDAR, inputs)
        return substitutions


class RetentionSweepServiceArtifact(_SystemdArtifact):
    """Render the nightly chat, upload, and feedback sweep on every host."""

    name = "gideon-retention-sweep-service"
    relative_path = "systemd/gideon-retention-sweep.service"
    template_paths = (_RETENTION_SWEEP_SERVICE_TEMPLATE,)

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["timeout_start_seconds"] = str(RETENTION_SWEEP_TIMEOUT_START_SECONDS)
        return substitutions


class RetentionSweepTimerArtifact(_SystemdArtifact):
    """Render the persistent office-zoned retention sweep timer."""

    name = "gideon-retention-sweep-timer"
    relative_path = "systemd/gideon-retention-sweep.timer"
    template_paths = (_RETENTION_SWEEP_TIMER_TEMPLATE,)

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["calendar"] = _calendar_with_zone(RETENTION_SWEEP_CALENDAR, inputs)
        return substitutions


class AnnouncementsSyncServiceArtifact(_SystemdArtifact):
    """Render the announcement reconciliation service on every host."""

    name = "gideon-announcements-sync-service"
    relative_path = "systemd/gideon-announcements-sync.service"
    template_paths = (_ANNOUNCEMENTS_SYNC_SERVICE_TEMPLATE,)

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["timeout_start_seconds"] = str(ANNOUNCEMENTS_SYNC_TIMEOUT_START_SECONDS)
        return substitutions


class AnnouncementsSyncTimerArtifact(_SystemdArtifact):
    """Render the office-zoned timer that syncs announcements every minute."""

    name = "gideon-announcements-sync-timer"
    relative_path = "systemd/gideon-announcements-sync.timer"
    template_paths = (_ANNOUNCEMENTS_SYNC_TIMER_TEMPLATE,)

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["calendar"] = _calendar_with_zone(ANNOUNCEMENTS_SYNC_CALENDAR, inputs)
        return substitutions


class AttentionCountServiceArtifact(_SystemdArtifact):
    """Render the service that records the firing page count on every host."""

    name = "gideon-attention-count-service"
    relative_path = "systemd/gideon-attention-count.service"
    template_paths = (_ATTENTION_COUNT_SERVICE_TEMPLATE,)

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["timeout_start_seconds"] = str(ATTENTION_COUNT_TIMEOUT_START_SECONDS)
        return substitutions


class AttentionCountTimerArtifact(_SystemdArtifact):
    """Render the office-zoned timer for the firing page count."""

    name = "gideon-attention-count-timer"
    relative_path = "systemd/gideon-attention-count.timer"
    template_paths = (_ATTENTION_COUNT_TIMER_TEMPLATE,)

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["calendar"] = _calendar_with_zone(ATTENTION_COUNT_CALENDAR, inputs)
        return substitutions


class MattersSwitchServiceArtifact(_SystemdArtifact):
    """Switch a filled matters generation for the release embedding space."""

    name = "gideon-matters-switch-service"
    relative_path = "systemd/gideon-matters-switch.service"
    template_paths = (_MATTERS_SWITCH_SERVICE_TEMPLATE,)

    def applies(self, inputs: RenderInputs) -> bool:
        return inputs.profile.embedding_space is not None

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        from gideon.host.index import matters

        substitutions = dict(super()._substitutions(inputs))
        space = inputs.profile.embedding_space
        assert space is not None
        substitutions["generation"] = matters.generation_name(space.id)
        substitutions["timeout_start_seconds"] = str(MATTERS_SWITCH_TIMEOUT_START_SECONDS)
        return substitutions


class MattersSwitchTimerArtifact(_SystemdArtifact):
    """Check for a completed matters fill on the office clock."""

    name = "gideon-matters-switch-timer"
    relative_path = "systemd/gideon-matters-switch.timer"
    template_paths = (_MATTERS_SWITCH_TIMER_TEMPLATE,)

    def applies(self, inputs: RenderInputs) -> bool:
        return inputs.profile.embedding_space is not None

    def _substitutions(self, inputs: RenderInputs) -> Mapping[str, str]:
        substitutions = dict(super()._substitutions(inputs))
        substitutions["calendar"] = _calendar_with_zone(MATTERS_SWITCH_CALENDAR, inputs)
        return substitutions
