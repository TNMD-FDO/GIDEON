"""Pure Grafana configuration and dashboard rendering."""

import json
from dataclasses import dataclass
from pathlib import PurePosixPath
from textwrap import indent
from typing import Any, Final

from gideon.host import tree
from gideon.host.index import generations
from gideon.host.index.reserve import ALERT_RESERVE_MULTIPLIER
from gideon.host.ldap import bind_identity
from gideon.host.render import (
    Artifact,
    RenderInputs,
    VerbatimArtifact,
    substitute_template,
    template_text,
    unfilled_placeholder,
)
from gideon.host.render.api import API_JOB_NAME, API_METRICS_JOB_NAME, api_enabled
from gideon.host.render.engine import ENGINE_JOB_NAME
from gideon.host.render.loki import (
    LOKI_DATASOURCE_NAME,
    LOKI_DATASOURCE_UID,
    loki_http_url,
)
from gideon.host.render.opensearch import OPENSEARCH_JOB_NAME
from gideon.host.render.prometheus import DCGM_JOB_NAME
from gideon.host.render.searxng import SEARXNG_JOB_NAME, search_enabled
from gideon.host.render.systemd import (
    NIGHTLY_GENERATION_SUITES,
    ArchivePushServiceArtifact,
    BackupServiceArtifact,
    DrillServiceArtifact,
    NightlyServiceArtifact,
    VerifyServiceArtifact,
    nightly_suites,
)
from gideon.host.render.worker import DENSE_QUEUE, WORKER_JOB_NAME
from gideon.host.steps.command import INSTALL_HOME

LDAP_TEMPLATE: Final = "grafana/ldap.toml.tmpl"
DATASOURCES_TEMPLATE: Final = "grafana/provisioning/datasources/datasources.yaml.tmpl"
ROWS_ROLE: Final[str] = "gideon_ro_grafana"
ROWS_SECRET_NAME: Final[str] = "postgres_gideon_ro_grafana_password"
DASHBOARDS_TEMPLATE: Final = "grafana/provisioning/dashboards/provider.yaml.tmpl"
# The Overview's relative path in the rendered tree.
OVERVIEW_PATH: Final = "grafana/dashboards/overview.json"
# The source template for the Overview dashboard.
OVERVIEW_TEMPLATE: Final = OVERVIEW_PATH
BACKUP_TEMPLATE: Final = "grafana/dashboards/backup.json"
GPU_TEMPLATE: Final = "grafana/dashboards/gpu.json"
RETRIEVAL_TEMPLATE: Final = "grafana/dashboards/retrieval.json"
GENERATION_TEMPLATE: Final = "grafana/dashboards/generation.json"
EVAL_TEMPLATE: Final = "grafana/dashboards/evaluation.json"
CORPUS_TEMPLATE: Final = "grafana/dashboards/corpus.json"
RETENTION_TEMPLATE: Final = "grafana/dashboards/retention.json"
CONTACT_POINTS_TEMPLATE: Final = "grafana/provisioning/alerting/contact-points.yaml.tmpl"
PAGE_MESSAGE_TEMPLATE: Final = "grafana/provisioning/alerting/page-message.tmpl"
# Content indentation under the contact-points template's `message: |` keys.
_PAGE_MESSAGE_INDENT: Final = " " * 12
POLICIES_TEMPLATE: Final = "grafana/provisioning/alerting/policies.yaml.tmpl"
TIME_INTERVALS_TEMPLATE: Final = "grafana/provisioning/alerting/time-intervals.yaml.tmpl"
RULES_TEMPLATE: Final = "grafana/provisioning/alerting/rules.yaml.tmpl"
PLUGINS_TEMPLATE: Final = "grafana/provisioning/plugins/plugins.yaml"
DRIFT_RULE_TEMPLATE: Final = "grafana/provisioning/alerting/driver-drift-rule.yaml.tmpl"
ENGINE_RULE_TEMPLATE: Final = "grafana/provisioning/alerting/engine-down-rule.yaml.tmpl"
# The selected profile's requires supplies both floors. No pending period:
# memory moves only at boot and a lost card is not transient. The count yields
# zero with every card gone, nothing when the exporter is down, leaving that
# page to Target down alone; both rules keep no data OK.
PROFILE_FLOOR_RULE_TEMPLATE: Final = "grafana/provisioning/alerting/profile-floor-rules.yaml.tmpl"
# The host-unit rules page on the registry, runner, and archive push units,
# which only the build box runs.
HOST_UNIT_RULE_TEMPLATE: Final = "grafana/provisioning/alerting/host-unit-rule.yaml.tmpl"
# The search probe's rule: its own template like the two
# GPU-host rules, rendered only while SearXNG is; "Target down" reads a scrape's
# `up`, which the blackbox exporter keeps at 1 while the probe itself fails,
# so each probe has a `probe_success` rule of its own.
SEARCH_RULE_TEMPLATE: Final = "grafana/provisioning/alerting/search-probe-rule.yaml.tmpl"
# The API probe's rule, rendered while the GPU-only API service is present.
API_RULE_TEMPLATE: Final = "grafana/provisioning/alerting/api-probe-rule.yaml.tmpl"
TURN_RULES_TEMPLATE: Final = "grafana/provisioning/alerting/turn-rules.yaml.tmpl"
NIGHTLY_RULE_TEMPLATE: Final = "grafana/provisioning/alerting/nightly-run-rules.yaml.tmpl"
ARCHIVE_RULE_TEMPLATE: Final = "grafana/provisioning/alerting/archive-push-rule.yaml.tmpl"
MATTER_RULE_TEMPLATE: Final = "grafana/provisioning/alerting/matter-unowned-rule.yaml.tmpl"
SEARCH_ROOM_RULES_TEMPLATE: Final = "grafana/provisioning/alerting/search-room-rules.yaml.tmpl"
UPSTREAM_RULE_TEMPLATE: Final = "grafana/provisioning/alerting/upstream-watch-rule.yaml.tmpl"
UPSTREAM_DELETE_TEMPLATE: Final = "grafana/provisioning/alerting/upstream-watch-delete.yaml.tmpl"
UPSTREAM_RULE_UID: Final = "gideon-upstream-watch-notice"
CONFLICTS_WALL_RULE_TEMPLATE: Final = "grafana/provisioning/alerting/conflicts-wall-rule.yaml.tmpl"
UPLOAD_RULE_TEMPLATE: Final = "grafana/provisioning/alerting/upload-deadline-rule.yaml.tmpl"
# The local break-glass administrator; the password is the generated
# print-once secret `grafana_admin_password`.
GRAFANA_ADMIN_USER: Final = "grafana-admin"
# Successful query responses and 4xx metadata warnings can include the search
# text, so this logger starts at error. Failed resource calls still log their
# URLs at error because Grafana's filter has no higher level.
GRAFANA_LOKI_LOG_FILTER: Final = "tsdb.loki:error"
# Where the container sees the rendered boards; the provisioning provider
# names the same path.
DASHBOARDS_MOUNT: Final = "/etc/grafana/dashboards"
# The ingress route and Grafana root URL path.
GRAFANA_SUB_PATH: Final = "/grafana/"
# The pinned Grafana frontend's silences route under the sub path, read from
# the image's bundle; re-read at a Grafana pin bump.
GRAFANA_SILENCES_ROUTE: Final = "alerting/silences"
# The Overview panels whose content the render fills, and the sentinel strings
# the template carries in their place, so the file on disk stays valid JSON.
START_HERE_TITLE: Final = "Start here"
BACKUP_SET_AGE_TITLE: Final = "Backup set age"
BACKUP_PUSH_AGE_TITLE: Final = "Backup push age"
FILESYSTEMS_FREE_TITLE: Final = "Filesystems free"
CERTIFICATE_DAYS_LEFT_TITLE: Final = "Certificate days left"
PASSING_DRILL_AGE_TITLE: Final = "Passing drill age"
HOST_DETAIL_TITLE: Final = "Host detail"
CONTAINER_MEMORY_TITLE: Final = "Container memory"
CONTAINER_SHARE_TITLE: Final = "Container memory share of limit"
OVERVIEW_SENTINELS: Final = (
    "start_here",
    "drill_threshold",
    "drill_days",
    "backup_threshold",
    "backup_hours",
    "filesystem_percent",
    "certificate_days",
    "compose_project",
)
# The Overview's home dashboard path inside the container.
HOME_DASHBOARD_PATH: Final = DASHBOARDS_MOUNT + "/" + PurePosixPath(OVERVIEW_PATH).name
# export_tree_url owns the public export link shape for the card and page email.
PUBLIC_REPOSITORY_URL: Final = "https://github.com/TNMD-FDO/GIDEON"


def export_tree_url(release: str) -> str:
    """Return the public export tree's URL at a release."""

    return f"{PUBLIC_REPOSITORY_URL}/blob/v{release}"


# These are the maximum gaps permitted by the actual Saturday calendars, not
# the nominal cadence: 1w is seven days; a 2w run on days 15–21 can miss the
# next month's first-week Saturday by 21 days; first-week 1m Saturdays can be
# 35 days apart; 3m can span Jul 1 → Oct 7 or Oct 1 → Jan 7 (98 days); 6m can
# span Jul 1 → Jan 7 (189 days: 184 + 6, rounded down to the Saturday multiple
# of seven); and 1y can span Jan 1 → Jan 7 across a leap year (371 days). Two
# Saturdays are always a multiple of seven days apart, so each gap is one.
DRILL_MAX_GAP_DAYS: Final[dict[str, int]] = {
    "1w": 7,
    "2w": 21,
    "1m": 35,
    "3m": 98,
    "6m": 189,
    "1y": 371,
}
# The "Engine down" rule's pending period. A measurement on the box found the
# engine healthy 57 s after a plain `compose start` and 185 s after a cold
# recreate (the bound is ENGINE_READY_SECONDS): the period must clear both, so
# a deliberate stop/start or an apply's recreate never pages, and it stays
# below the core-service rules' ten minutes because the frontend shows nothing
# while the engine is away (its model list keeps the last fetch). A first
# start that outruns it pages once and resolves by itself.
ENGINE_PENDING_PERIOD: Final = "5m"
# The timer starts at 22:00, but an engine wait may defer a run until 06:00.
# Consecutive starts can be 32 hours apart; 36 hours leaves room for that
# wait and pages a missed night at about 10:00. This is a starting value.
NIGHTLY_OVERDUE_SECONDS: Final = 36 * 3600
# The generation record's served state, a copy of the table's check held by test:
# without one, the nightly rules read nothing for a suite that reads a generation.
NIGHTLY_LIVE_STATE: Final = "live"
# The timer services another rule pages for. Any service missing here is read by
# "Timer unit failed", so a unit added later pages by default.
_TIMER_SERVICES_PAGED_ELSEWHERE: Final = frozenset({
    # Backup unit failed.
    BackupServiceArtifact.relative_path,
    DrillServiceArtifact.relative_path,
    VerifyServiceArtifact.relative_path,
    # Archive push failed.
    ArchivePushServiceArtifact.relative_path,
    # Nightly run failed, Nightly run aborted, and Nightly run overdue.
    NightlyServiceArtifact.relative_path,
})
# exempt: sampling window, a starting value that bridges the announcements sync's
# restart each minute and leaves room for a minute of missed scrapes.
TIMER_FAILED_WINDOW: Final = "3m"
# exempt: sampling window, a starting value equal to the announcements sync's period,
# so a success in the last minute is seen whenever the rule is evaluated.
TIMER_INACTIVE_WINDOW: Final = "1m"
# exempt: schedule — the weekly archive push plus one day's grace.
ARCHIVE_PUSH_OVERDUE_SECONDS: Final = 8 * 86400
# exempt: schedule — a new upstream notice pages for one full weekly interval.
UPSTREAM_NOTICE_DAYS: Final = 7
# exempt: schedule — longer than the notice's window, so its email is sent once.
UPSTREAM_REPEAT: Final = "8d"
# exempt: schedule — a starting value longer than the incident window so an
# unchanged group is never re-sent during that window.
INCIDENT_REPEAT: Final = "8d"
# exempt: schedule — Grafana's five-day default would forget a sent notice before
# the repeat ends and send it again.
NOTIFICATION_LOG_RETENTION: Final = "8d"
# exempt: schedule — a starting value for how long a conflicts-wall incident fires.
INCIDENT_WINDOW_DAYS: Final = 7
UPLOAD_DEADLINE_HITS_TABLE: Final = "upload_deadline_hits"
# exempt: sampling window, longer than E74's deadline so an immediate retry
# that hits the deadline again extends the same page.
UPLOAD_DEADLINE_WINDOW_MINUTES: Final = 60
# Matches the kind written by the turn service.
CONFLICTS_WALL_DENIAL_KIND: Final = "conflicts_wall_denial"
# The frontend creates knowledge-base ids with str(uuid4()).
KNOWLEDGE_BASE_ID_PATTERN: Final = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
# The lines below set the Overview's colours and their page rules' thresholds.
# "Backup set overdue" and "Push overdue": a nightly set or push with two
# hours of grace past the day.
BACKUP_OVERDUE_SECONDS: Final = 26 * 3600
# exempt: fixed by rule. "Data volume low" and "Host filesystem low" share
# this percent floor. The data volume's second line comes from index/reserve.py;
# the Overview keeps the percent since the second line depends on the record.
FILESYSTEM_LOW_PERCENT: Final = 15
# exempt: a starting floor for warning before uploads stop, independent of the page estimate.
SEARCH_ROOM_LOW_PERCENT: Final = 15
# "TLS certificate expiring": two weeks' lead time, since a renewal comes from
# the office CA.
CERTIFICATE_EXPIRING_SECONDS: Final = 14 * 86400
# The queue is shared by all callers, so the timeout rule reads every source.
RERANK_QUEUE_TIMEOUTS_METRIC: Final = "gideon_turn_rerank_queue_timeouts_total"
# exempt: sampling window, a starting value for observing rerank timeouts.
RERANK_TIMEOUTS_WINDOW_MINUTES: Final = 15
# The SLO grades users' turns so eval traffic cannot page.
TURN_SLO_SOURCE: Final = "user"
# Every measure in TURN_SLO_MEASURES grades p95 by requiring at least this share within its bound.
TURN_SLO_SHARE: Final = 0.95
# exempt: sampling window, a starting value shorter than the pending period
# so a single slow turn cannot sustain a breach.
TURN_SLO_WINDOW_MINUTES: Final = 10
# fixed by rule: an SLO breach pages once it has held for fifteen minutes.
TURN_SLO_PENDING_PERIOD: Final = "15m"
# Matches the worker metrics series and its running status.
WORKER_QUEUE_JOBS_METRIC: Final = "gideon_worker_queue_jobs"
WORKER_DOING_STATUS: Final = "doing"
# Copies of worker/metrics.py's runs counter and worker/reconcile.py's outcome for a read with no dropped rows.
RECONCILE_RUNS_METRIC: Final = "gideon_worker_reconcile_runs_total"
RECONCILE_COMPLETE_OUTCOME: Final = "complete"
# exempt: sampling window matching the other liveness pages, 20 missed reads at E86's interval.
RECONCILE_WINDOW_MINUTES: Final = 10
# Matches the turn service's count and the labels for an unavailable live generation.
TURNS_METRIC: Final = "gideon_turn_turns_total"
TURN_FAILED_OUTCOME: Final = "failed"
TURN_NO_LIVE_GENERATION_STATE: Final = "no_live_generation"
# exempt: sampling window, a starting value for observing unavailable Legal search.
SEARCH_UNAVAILABLE_WINDOW_MINUTES: Final = 15
# Matches the turn service's count of unconfirmed audit rows.
AUDIT_ROWS_UNCONFIRMED_METRIC: Final = "gideon_turn_audit_rows_unconfirmed_total"
# exempt: sampling window, a starting value for observing unconfirmed audit rows.
AUDIT_UNCONFIRMED_WINDOW_MINUTES: Final = 15


@dataclass(frozen=True, slots=True)
class TurnSloMeasure:
    """A latency histogram and its bucket at the SLO bound."""

    name: str
    series: str
    bound_seconds: int
    edge: str


TURN_SLO_MEASURES: Final = (
    # M1: use the stored bucket edge at the retrieval latency bound.
    TurnSloMeasure("M1", "gideon_turn_retrieval_seconds", 1, "1.0"),
    # M2: use the stored bucket edge at the through-rerank latency bound.
    TurnSloMeasure("M2", "gideon_turn_through_rerank_seconds", 6, "6.0"),
    # M4: use the first-paragraph bucket at Appendix B's starting target.
    TurnSloMeasure("M4", "gideon_turn_first_paragraph_seconds", 120, "120.0"),
    # M5: use the generated-answer completion bucket at Appendix B's starting target.
    TurnSloMeasure("M5", "gideon_turn_complete_seconds", 300, "300.0"),
)


def turn_slo_share_expression(measure: TurnSloMeasure) -> str:
    """Return the share of users' turns at or under one measure's bound."""

    labels = f'job="{API_METRICS_JOB_NAME}",source="{TURN_SLO_SOURCE}"'
    window = f"[{TURN_SLO_WINDOW_MINUTES}m]"
    # Sum both sides to drop their labels, including the bucket's le.
    bucket = f'sum(increase({measure.series}_bucket{{{labels},le="{measure.edge}"}}{window}))'
    count = f"sum(increase({measure.series}_count{{{labels}}}{window}))"
    return f"({bucket} / {count}) and {count} > 0"


def turn_slo_build_mark(share: str) -> str:
    """Mark a breaching M1 share when an index job ran in the window.

    In Grafana, a failed query or one returning no data makes the whole rule
    read no data, which this rule treats as OK. A second query could silence
    every measure. Keeping the mark inside M1 lets an absent worker series fall
    back to the plain share. Shares at or above the line keep their value, so a
    build alone fires nothing.
    """

    worker_jobs = (
        f'{WORKER_QUEUE_JOBS_METRIC}{{job="{WORKER_JOB_NAME}",queue="{DENSE_QUEUE}",'
        f'status="{WORKER_DOING_STATUS}"}}[{TURN_SLO_WINDOW_MINUTES}m]'
    )
    return (
        f"((({share}) < {TURN_SLO_SHARE}) - on() "
        f"(max(max_over_time({worker_jobs})) > bool 0)) or ({share})"
    )


def turn_slo_query() -> str:
    """Return the alert query with one labelled result per measure."""

    branches = []
    for measure in TURN_SLO_MEASURES:
        share = turn_slo_share_expression(measure)
        if measure.series == TURN_SLO_MEASURES[0].series:
            share = turn_slo_build_mark(share)
        branches.append(f'(label_replace({share}, "measure", "{measure.name}", "", ""))')
    return " or ".join(branches)


def drill_overdue_seconds(interval: str) -> int:
    """Return the maximum calendar gap plus the three-day overdue grace."""

    try:
        return DRILL_MAX_GAP_DAYS[interval] * 86400 + 259200
    except KeyError as exc:
        raise ValueError(
            "Render input backup.drill_interval is unsupported. "
            "Correct backup.drill_interval, then re-run render."
        ) from exc


def _timer_failure_units(inputs: RenderInputs) -> tuple[str, ...]:
    """Return the rendered timer services that need a failure page."""

    # The registry imports the Grafana artifacts.
    from gideon.host.render import ARTIFACTS

    return tuple(sorted(
        PurePosixPath(artifact.relative_path).name
        for artifact in ARTIFACTS
        if artifact.relative_path.startswith("systemd/")
        and artifact.relative_path.endswith(".service")
        and artifact.relative_path not in _TIMER_SERVICES_PAGED_ELSEWHERE
        and artifact.applies(inputs)
    ))


class GrafanaLdapArtifact(Artifact):
    """Grafana's LDAP server and its one group mapping (the admins group)."""

    name = "grafana-ldap"
    relative_path = "grafana/ldap.toml"
    owners = ("grafana",)
    template_paths = (LDAP_TEMPLATE,)

    def emit(self, inputs: RenderInputs) -> str:
        ldap = inputs.site.auth.ldap
        return substitute_template(
            inputs,
            LDAP_TEMPLATE,
            {
                "ldap_host": json.dumps(ldap.host),
                "ldap_port": ldap.port,
                "bind_identity": json.dumps(bind_identity(ldap.bind_user, ldap.host)),
                "search_base": json.dumps(ldap.search_base),
                "admins_group_dn": json.dumps(ldap.admins_group_dn),
            },
        )


class GrafanaDatasourcesArtifact(Artifact):
    """The fixed Prometheus, read-only PostgreSQL, and Loki data sources."""

    name = "grafana-datasources"
    relative_path = "grafana/provisioning/datasources/datasources.yaml"
    owners = ("grafana",)
    template_paths = (DATASOURCES_TEMPLATE,)

    def emit(self, inputs: RenderInputs) -> str:
        return substitute_template(
            inputs,
            DATASOURCES_TEMPLATE,
            {
                "rows_role": ROWS_ROLE,
                "rows_secret_name": ROWS_SECRET_NAME,
                "loki_name": LOKI_DATASOURCE_NAME,
                "loki_uid": LOKI_DATASOURCE_UID,
                "loki_url": loki_http_url(),
            },
        )


class GrafanaDashboardsProviderArtifact(Artifact):
    """The file-backed GIDEON dashboard provider."""

    name = "grafana-dashboards-provider"
    relative_path = "grafana/provisioning/dashboards/provider.yaml"
    owners = ("grafana",)
    template_paths = (DASHBOARDS_TEMPLATE,)

    def emit(self, inputs: RenderInputs) -> str:
        return substitute_template(inputs, DASHBOARDS_TEMPLATE, {"dashboards_mount": DASHBOARDS_MOUNT})


def _render_page_message(inputs: RenderInputs) -> str:
    body = substitute_template(
        inputs, PAGE_MESSAGE_TEMPLATE, {"export_tree_url": export_tree_url(inputs.release)},
    )
    # The placeholder's own line ending closes the block.
    return indent(body.removesuffix("\n"), _PAGE_MESSAGE_INDENT)


class GrafanaContactPointsArtifact(Artifact):
    """Provision email contact points with one body shared by page, upstream, and incident."""

    name = "grafana-contact-points"
    relative_path = "grafana/provisioning/alerting/contact-points.yaml"
    owners = ("grafana",)
    template_paths = (CONTACT_POINTS_TEMPLATE, PAGE_MESSAGE_TEMPLATE)

    def emit(self, inputs: RenderInputs) -> str:
        return substitute_template(
            inputs,
            CONTACT_POINTS_TEMPLATE,
            {
                "recipients": ";".join(inputs.site.alerts.recipients),
                "short_name": inputs.site.office.short_name,
                "page_message": _render_page_message(inputs),
            },
        )


class GrafanaPoliciesArtifact(Artifact):
    """Provision the page policy and its heartbeat, nudge, upstream, and incident routes."""

    name = "grafana-policies"
    relative_path = "grafana/provisioning/alerting/policies.yaml"
    owners = ("grafana",)
    template_paths = (POLICIES_TEMPLATE,)

    def emit(self, inputs: RenderInputs) -> str:
        return substitute_template(
            inputs,
            POLICIES_TEMPLATE,
            {"upstream_repeat": UPSTREAM_REPEAT, "incident_repeat": INCIDENT_REPEAT},
        )


class GrafanaTimeIntervalsArtifact(Artifact):
    """Provision the office-time Saturday heartbeat and Monday nudge windows."""

    name = "grafana-time-intervals"
    relative_path = "grafana/provisioning/alerting/time-intervals.yaml"
    owners = ("grafana",)
    template_paths = (TIME_INTERVALS_TEMPLATE,)

    def emit(self, inputs: RenderInputs) -> str:
        return substitute_template(
            inputs,
            TIME_INTERVALS_TEMPLATE,
            {"timezone": inputs.site.office.timezone},
        )


class GrafanaRulesArtifact(Artifact):
    """Provision page-class rules and the nudge and heartbeat dashboard-class rules."""

    name = "grafana-rules"
    relative_path = "grafana/provisioning/alerting/rules.yaml"
    owners = ("grafana",)
    template_paths = (
        RULES_TEMPLATE,
        DRIFT_RULE_TEMPLATE,
        ENGINE_RULE_TEMPLATE,
        HOST_UNIT_RULE_TEMPLATE,
        SEARCH_RULE_TEMPLATE,
        API_RULE_TEMPLATE,
        TURN_RULES_TEMPLATE,
        NIGHTLY_RULE_TEMPLATE,
        ARCHIVE_RULE_TEMPLATE,
        MATTER_RULE_TEMPLATE,
        SEARCH_ROOM_RULES_TEMPLATE,
        UPSTREAM_RULE_TEMPLATE,
        UPSTREAM_DELETE_TEMPLATE,
        CONFLICTS_WALL_RULE_TEMPLATE,
        UPLOAD_RULE_TEMPLATE,
        PROFILE_FLOOR_RULE_TEMPLATE,
    )

    def emit(self, inputs: RenderInputs) -> str:
        # The engine, drift, and floor rules are their own templates so the
        # rules file carries no code: the engine and floor rules on every GPU
        # host, the drift rule only when host.lock records a tested driver
        # version. A no-GPU host renders none; the host-unit rule belongs only
        # to the build box.
        # The nightly run's rules render where its unit does, on a GPU host,
        # each query enumerating the unit's suites so one that never ran
        # still has a series.
        # The upstream rule belongs to the build box. Other hosts delete it
        # explicitly because file provisioning retains omitted rules.
        # Every host records matters and reconciles their owners, so each renders the matter rule.
        # The incident rule renders where gideon-api does since only its turns write the rows.
        # Every host has the worker and the hits table. Without gideon-api no upload opens and the count is zero.
        # Every host runs the worker and vector store and records their search room.
        # Timer unit failed covers rendered timer services without their own failure page.
        # The same reconcile rule covers every host since each runs the worker and the frontend.
        # Target down's exclusion of the engine job is one text on every host,
        # inert where no engine job exists.
        driver = inputs.lock.driver.tested
        engine_rule = (
            ""
            if inputs.no_gpu
            else substitute_template(
                inputs,
                ENGINE_RULE_TEMPLATE,
                {"engine_job": ENGINE_JOB_NAME, "pending": ENGINE_PENDING_PERIOD},
            )
        )
        driver_rule = (
            ""
            if inputs.no_gpu or driver is None
            else substitute_template(inputs, DRIFT_RULE_TEMPLATE, {"driver": driver})
        )
        profile_rules = (
            ""
            if inputs.no_gpu
            else substitute_template(
                inputs,
                PROFILE_FLOOR_RULE_TEMPLATE,
                {
                    "dram_gb": inputs.profile.requires.dram_gb,
                    "gpu_count": inputs.profile.requires.gpu.count,
                    "dcgm_job": DCGM_JOB_NAME,
                },
            )
        )
        search_rule = (
            substitute_template(inputs, SEARCH_RULE_TEMPLATE, {"search_job": SEARXNG_JOB_NAME})
            if search_enabled(inputs)
            else ""
        )
        api_rule = (
            substitute_template(inputs, API_RULE_TEMPLATE, {"api_job": API_JOB_NAME})
            if api_enabled(inputs.no_gpu)
            else ""
        )
        turn_rules = (
            substitute_template(
                inputs,
                TURN_RULES_TEMPLATE,
                {
                    "api_metrics_job": API_METRICS_JOB_NAME,
                    "rerank_timeouts_metric": RERANK_QUEUE_TIMEOUTS_METRIC,
                    "rerank_timeouts_window_minutes": RERANK_TIMEOUTS_WINDOW_MINUTES,
                    "rerank_timeouts_window_seconds": RERANK_TIMEOUTS_WINDOW_MINUTES * 60,
                    "slo_query": turn_slo_query(),
                    "slo_window_seconds": TURN_SLO_WINDOW_MINUTES * 60,
                    "slo_share": TURN_SLO_SHARE,
                    "slo_pending_period": TURN_SLO_PENDING_PERIOD,
                    "turns_metric": TURNS_METRIC,
                    "turn_failed_outcome": TURN_FAILED_OUTCOME,
                    "turn_no_live_generation_state": TURN_NO_LIVE_GENERATION_STATE,
                    "search_unavailable_window_minutes": SEARCH_UNAVAILABLE_WINDOW_MINUTES,
                    "search_unavailable_window_seconds": SEARCH_UNAVAILABLE_WINDOW_MINUTES * 60,
                    "audit_rows_unconfirmed_metric": AUDIT_ROWS_UNCONFIRMED_METRIC,
                    "audit_unconfirmed_window_minutes": AUDIT_UNCONFIRMED_WINDOW_MINUTES,
                    "audit_unconfirmed_window_seconds": AUDIT_UNCONFIRMED_WINDOW_MINUTES * 60,
                },
            ).removesuffix("\n")
            if api_enabled(inputs.no_gpu)
            else ""
        )
        # The placeholder's own line ends the block; other hosts carry an empty line.
        host_unit_rule = (
            substitute_template(
                inputs, HOST_UNIT_RULE_TEMPLATE,
                {"archive_unit": PurePosixPath(ArchivePushServiceArtifact.relative_path).name},
            ).removesuffix("\n")
            if inputs.build_box
            else ""
        )
        nightly_rules = (
            substitute_template(
                inputs,
                NIGHTLY_RULE_TEMPLATE,
                {
                    "nightly_suites": ", ".join(
                        f"('{suite}', {'true' if suite in NIGHTLY_GENERATION_SUITES else 'false'})"
                        for suite in nightly_suites(inputs)
                    ),
                    "collection": generations.COLLECTIONS[0].name,
                    "live_state": NIGHTLY_LIVE_STATE,
                    "overdue_seconds": NIGHTLY_OVERDUE_SECONDS,
                    "missing_age_seconds": NIGHTLY_OVERDUE_SECONDS + 1,
                },
            ).removesuffix("\n")
            if not inputs.no_gpu
            else ""
        )
        archive_rules = (
            substitute_template(
                inputs, ARCHIVE_RULE_TEMPLATE,
                {"archive_threshold": ARCHIVE_PUSH_OVERDUE_SECONDS},
            ).removesuffix("\n")
            if inputs.build_box
            else ""
        )
        search_room_rules = substitute_template(
            inputs, SEARCH_ROOM_RULES_TEMPLATE,
            {"search_room_low_percent": SEARCH_ROOM_LOW_PERCENT},
        ).removesuffix("\n")
        upstream_rules = (
            substitute_template(
                inputs, UPSTREAM_RULE_TEMPLATE,
                {"upstream_uid": UPSTREAM_RULE_UID, "upstream_notice_days": UPSTREAM_NOTICE_DAYS},
            ).removesuffix("\n")
            if inputs.build_box
            else ""
        )
        matter_rules = substitute_template(
            inputs, MATTER_RULE_TEMPLATE,
            {"timezone": inputs.site.office.timezone.replace("'", "''")},
        ).removesuffix("\n")
        incident_rules = (
            substitute_template(
                inputs,
                CONFLICTS_WALL_RULE_TEMPLATE,
                {
                    "denial_kind": CONFLICTS_WALL_DENIAL_KIND,
                    "incident_window_days": INCIDENT_WINDOW_DAYS,
                    "knowledge_base_id_pattern": KNOWLEDGE_BASE_ID_PATTERN,
                },
            ).removesuffix("\n")
            if api_enabled(inputs.no_gpu)
            else ""
        )
        upload_rules = substitute_template(
            inputs,
            UPLOAD_RULE_TEMPLATE,
            {
                "upload_deadline_hits_table": UPLOAD_DEADLINE_HITS_TABLE,
                "upload_deadline_window_minutes": UPLOAD_DEADLINE_WINDOW_MINUTES,
            },
        ).removesuffix("\n")
        rules = substitute_template(
            inputs,
            RULES_TEMPLATE,
            {
                "drill_threshold": drill_overdue_seconds(inputs.site.backup.drill_interval),
                "backup_threshold": BACKUP_OVERDUE_SECONDS,
                "filesystem_percent": FILESYSTEM_LOW_PERCENT,
                "reserve_multiplier": ALERT_RESERVE_MULTIPLIER,
                "certificate_threshold": CERTIFICATE_EXPIRING_SECONDS,
                "certificate_days": CERTIFICATE_EXPIRING_SECONDS // 86400,
                "timer_failure_units": "|".join(_timer_failure_units(inputs)),
                "timer_failed_window": TIMER_FAILED_WINDOW,
                "timer_inactive_window": TIMER_INACTIVE_WINDOW,
                "reconcile_runs_metric": RECONCILE_RUNS_METRIC,
                "worker_job": WORKER_JOB_NAME,
                "reconcile_complete_outcome": RECONCILE_COMPLETE_OUTCOME,
                "reconcile_window_minutes": RECONCILE_WINDOW_MINUTES,
                "reconcile_window_seconds": RECONCILE_WINDOW_MINUTES * 60,
                "search_rules": search_rule,
                "api_rules": api_rule,
                "turn_rules": turn_rules,
                "gpu_rules": engine_rule + driver_rule + profile_rules,
                "host_unit_rules": host_unit_rule,
                "upstream_rules": upstream_rules,
                "nightly_rules": nightly_rules,
                "archive_rules": archive_rules,
                "matter_rules": matter_rules,
                "search_room_rules": search_room_rules,
                "incident_rules": incident_rules,
                "upload_rules": upload_rules,
                "engine_job": ENGINE_JOB_NAME,
                "opensearch_job": OPENSEARCH_JOB_NAME,
            },
        )
        if not inputs.build_box:
            rules += substitute_template(
                inputs, UPSTREAM_DELETE_TEMPLATE, {"upstream_uid": UPSTREAM_RULE_UID},
            )
        return rules


class GrafanaOverviewArtifact(Artifact):
    """Render the Overview's board links, page-rule thresholds, and project queries."""

    name = "grafana-overview"
    relative_path = OVERVIEW_PATH
    owners = ("grafana",)
    template_paths = (
        OVERVIEW_TEMPLATE, BACKUP_TEMPLATE, GPU_TEMPLATE, RETRIEVAL_TEMPLATE,
        GENERATION_TEMPLATE, EVAL_TEMPLATE, CORPUS_TEMPLATE, RETENTION_TEMPLATE,
    )

    def emit(self, inputs: RenderInputs) -> str:
        # Defer the compose -> services.grafana -> grafana import cycle.
        from gideon.host.render.compose import PROJECT_NAME

        document = json.loads(template_text(inputs, OVERVIEW_TEMPLATE))
        panels = {panel.get("title"): panel for panel in document["panels"]}
        start = panels.get(START_HERE_TITLE, {}).get("options", {})
        drill = panels.get(PASSING_DRILL_AGE_TITLE, {})
        threshold = drill_overdue_seconds(inputs.site.backup.drill_interval)
        filesystems = panels.get(FILESYSTEMS_FREE_TITLE, {})
        certificate = panels.get(CERTIFICATE_DAYS_LEFT_TITLE, {})
        _fill(start, "content", "start_here", start_here_markdown(inputs))
        _fill(_last_step(drill), "value", "drill_threshold", threshold)
        _fill(drill, "description", "drill_days", threshold // 86400)
        for title in (BACKUP_SET_AGE_TITLE, BACKUP_PUSH_AGE_TITLE):
            card = panels.get(title, {})
            _fill(_last_step(card), "value", "backup_threshold", BACKUP_OVERDUE_SECONDS)
            _fill(card, "description", "backup_hours", BACKUP_OVERDUE_SECONDS // 3600)
        _fill(_last_step(filesystems), "value", "filesystem_percent", FILESYSTEM_LOW_PERCENT)
        _fill(filesystems, "description", "filesystem_percent", FILESYSTEM_LOW_PERCENT)
        certificate_days = CERTIFICATE_EXPIRING_SECONDS // 86400
        _fill(_last_step(certificate), "value", "certificate_days", certificate_days)
        _fill(certificate, "description", "certificate_days", certificate_days)
        detail = panels.get(HOST_DETAIL_TITLE, {})
        memory_cards = {panel.get("title"): panel for panel in detail.get("panels", [])}
        for title in (CONTAINER_MEMORY_TITLE, CONTAINER_SHARE_TITLE):
            targets = memory_cards.get(title, {}).get("targets")
            if not targets:
                raise unfilled_placeholder(OVERVIEW_TEMPLATE, "compose_project")
            for target in targets:
                _fill(target, "expr", "compose_project", PROJECT_NAME)
        rendered = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
        for name in OVERVIEW_SENTINELS:
            if f"${name}" in rendered:
                raise unfilled_placeholder(OVERVIEW_TEMPLATE, name)
        return rendered


def _last_step(panel: dict[str, Any]) -> dict[str, object]:
    """Return a card's last threshold step, the one its line sits in."""

    steps = panel.get("fieldConfig", {}).get("defaults", {}).get("thresholds", {}).get("steps")
    return (steps or [{}])[-1]


def _fill(holder: dict[str, object], key: str, name: str, value: object) -> None:
    """Fill one Overview sentinel in place: a whole string takes the typed value, a phrase its text."""

    text = holder.get(key)
    sentinel = f"${name}"
    if not isinstance(text, str) or sentinel not in text:
        raise unfilled_placeholder(OVERVIEW_TEMPLATE, name)
    holder[key] = value if text == sentinel else text.replace(sentinel, str(value))


GrafanaPluginsArtifact = VerbatimArtifact(
    name="grafana-plugins",
    relative_path=PLUGINS_TEMPLATE,
    template_path=PLUGINS_TEMPLATE,
    owners=("grafana",),
)


GrafanaBackupArtifact = VerbatimArtifact(
    name="grafana-backup",
    relative_path="grafana/dashboards/backup.json",
    template_path=BACKUP_TEMPLATE,
    owners=("grafana",),
)

GrafanaGpuArtifact = VerbatimArtifact(
    name="grafana-gpu",
    relative_path="grafana/dashboards/gpu.json",
    template_path=GPU_TEMPLATE,
    owners=("grafana",),
    applies=lambda inputs: not inputs.no_gpu,
)

GrafanaRetrievalArtifact = VerbatimArtifact(
    name="grafana-retrieval",
    relative_path=RETRIEVAL_TEMPLATE,
    template_path=RETRIEVAL_TEMPLATE,
    owners=("grafana",),
    applies=lambda inputs: not inputs.no_gpu,
)

GrafanaGenerationArtifact = VerbatimArtifact(
    name="grafana-generation",
    relative_path=GENERATION_TEMPLATE,
    template_path=GENERATION_TEMPLATE,
    owners=("grafana",),
    applies=lambda inputs: not inputs.no_gpu,
)

# Grafana keys a provisioned board by its file's path. A uid changed inside the
# same file leaves the old board stored beside the new one, and the dashboard API
# answers an error for both. So the rendered file is named for the uid, and the
# two change together.
GrafanaEvalArtifact = VerbatimArtifact(
    name="grafana-eval",
    relative_path="grafana/dashboards/gideon-evaluation.json",
    template_path=EVAL_TEMPLATE,
    owners=("grafana",),
    applies=lambda inputs: not inputs.no_gpu,
)

# The stores, the worker, and the record exist on every host; the embed cards
# read nothing where no embedding server runs.
GrafanaCorpusArtifact = VerbatimArtifact(
    name="grafana-corpus",
    relative_path="grafana/dashboards/corpus.json",
    template_path=CORPUS_TEMPLATE,
    owners=("grafana",),
)

GrafanaRetentionArtifact = VerbatimArtifact(
    name="grafana-retention",
    relative_path=RETENTION_TEMPLATE,
    template_path=RETENTION_TEMPLATE,
    owners=("grafana",),
)

# The dashboard artifacts linked from the Overview, in display order.
FRONT_DOOR_BOARDS: Final = (
    GrafanaBackupArtifact,
    GrafanaGpuArtifact,
    GrafanaRetrievalArtifact,
    GrafanaGenerationArtifact,
    GrafanaEvalArtifact,
    GrafanaCorpusArtifact,
    GrafanaRetentionArtifact,
)


def start_here_markdown(inputs: RenderInputs) -> str:
    """Build the Overview's links to available boards and the start-here card."""

    links = []
    for board in FRONT_DOOR_BOARDS:
        if board.applies(inputs):
            dashboard = json.loads(template_text(inputs, board.template_paths[0]))
            links.append(f"- [{dashboard['title']}]({GRAFANA_SUB_PATH}d/{dashboard['uid']})")
    card_url = f"{export_tree_url(inputs.release)}/{tree.START_HERE_CARD}"
    paragraphs = (
        # One paragraph: the panel's fixed height holds every line only so.
        "On the box, run `gideon status` for what needs attention now. "
        "Before planned work, [silence the rule that would page]"
        f"({GRAFANA_SUB_PATH}{GRAFANA_SILENCES_ROUTE}).",
        "The other boards on this host:",
        "\n".join(links),
        f"The start-here card: `{INSTALL_HOME / tree.START_HERE_CARD}` on the box, "
        f'or <a href="{card_url}" target="_blank">in the public export at this release</a>.',
    )
    return "\n\n".join(paragraphs)
