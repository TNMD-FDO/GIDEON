"""Grafana configuration, alerting, and dashboard render contracts.

Rules, routes, contact points, and intervals are held at render alongside
LDAP, provisioning, and the Overview's cards, alert list, and start-here
links. Each graded card's line follows its rule's, and the alert list's filter
follows the status labels. Page and upstream receivers carry the runbook link
on every host kind. The upstream rule's statement follows the record's; the
notification log's retention is at least the route's repeat, which outlasts
the notice's window. Profile-floor figures follow the selected models lock,
with substitution checked against fictitious lock text.
"""

import json
import re
import tomllib
import unittest
import uuid
from dataclasses import replace
from itertools import combinations, groupby
from pathlib import Path
from typing import Any, get_args

import test_render
import yaml  # type: ignore[import-untyped]

from gideon.api.process import DEADLINE_SECONDS
from gideon.evaluation.slices import SLICE_RUNNERS, CallSurface
from gideon.host import owuitables
from gideon.host.archive import AUDIT_KIND as ARCHIVE_AUDIT_KIND
from gideon.host.corpus import record
from gideon.host.courts import load_court_map
from gideon.host.egress import load_egress_allowlist
from gideon.host.images import load_image_lock
from gideon.host.index import generations
from gideon.host.index.reserve import ALERT_RESERVE_MULTIPLIER
from gideon.host.lock import load_host_lock, load_host_lock_text
from gideon.host.models import (
    HardwareProfile,
    load_models_lock,
    load_models_lock_text,
    select_profile,
)
from gideon.host.render import ARTIFACTS, RenderInputs, VerbatimArtifact, render_all
from gideon.host.render.api import API_JOB_NAME, API_METRICS_JOB_NAME
from gideon.host.render.compose import PROJECT_NAME, service_blocks
from gideon.host.render.engine import ENGINE_JOB_NAME
from gideon.host.render.facts import HostFacts
from gideon.host.render.grafana import (
    ARCHIVE_PUSH_OVERDUE_SECONDS,
    AUDIT_ROWS_UNCONFIRMED_METRIC,
    AUDIT_UNCONFIRMED_WINDOW_MINUTES,
    BACKUP_PUSH_AGE_TITLE,
    BACKUP_SET_AGE_TITLE,
    BACKUP_TEMPLATE,
    CERTIFICATE_DAYS_LEFT_TITLE,
    CONFLICTS_WALL_DENIAL_KIND,
    CONTACT_POINTS_TEMPLATE,
    CONTAINER_MEMORY_TITLE,
    CONTAINER_SHARE_TITLE,
    DASHBOARDS_MOUNT,
    DATASOURCES_TEMPLATE,
    DRILL_MAX_GAP_DAYS,
    FILESYSTEM_LOW_PERCENT,
    FILESYSTEMS_FREE_TITLE,
    FRONT_DOOR_BOARDS,
    GRAFANA_ADMIN_USER,
    GRAFANA_SILENCES_ROUTE,
    GRAFANA_SUB_PATH,
    HOST_DETAIL_TITLE,
    INCIDENT_REPEAT,
    INCIDENT_WINDOW_DAYS,
    KNOWLEDGE_BASE_ID_PATTERN,
    NIGHTLY_LIVE_STATE,
    NIGHTLY_OVERDUE_SECONDS,
    NOTIFICATION_LOG_RETENTION,
    OVERVIEW_TEMPLATE,
    PAGE_MESSAGE_TEMPLATE,
    PASSING_DRILL_AGE_TITLE,
    PLUGINS_TEMPLATE,
    PUBLIC_REPOSITORY_URL,
    RECONCILE_COMPLETE_OUTCOME,
    RECONCILE_RUNS_METRIC,
    RECONCILE_WINDOW_MINUTES,
    RERANK_TIMEOUTS_WINDOW_MINUTES,
    ROWS_ROLE,
    ROWS_SECRET_NAME,
    SEARCH_ROOM_LOW_PERCENT,
    SEARCH_UNAVAILABLE_WINDOW_MINUTES,
    START_HERE_TITLE,
    TURN_FAILED_OUTCOME,
    TURN_NO_LIVE_GENERATION_STATE,
    TURN_SLO_MEASURES,
    TURN_SLO_PENDING_PERIOD,
    TURN_SLO_SHARE,
    TURN_SLO_WINDOW_MINUTES,
    TURNS_METRIC,
    UPLOAD_DEADLINE_HITS_TABLE,
    UPLOAD_DEADLINE_WINDOW_MINUTES,
    UPSTREAM_NOTICE_DAYS,
    UPSTREAM_REPEAT,
    UPSTREAM_RULE_UID,
    WORKER_DOING_STATUS,
    WORKER_QUEUE_JOBS_METRIC,
    GrafanaContactPointsArtifact,
    GrafanaDashboardsProviderArtifact,
    GrafanaDatasourcesArtifact,
    GrafanaEvalArtifact,
    GrafanaGenerationArtifact,
    GrafanaLdapArtifact,
    GrafanaOverviewArtifact,
    GrafanaPluginsArtifact,
    GrafanaPoliciesArtifact,
    GrafanaRetrievalArtifact,
    GrafanaRulesArtifact,
    GrafanaTimeIntervalsArtifact,
    export_tree_url,
    turn_slo_build_mark,
    turn_slo_share_expression,
)
from gideon.host.render.prometheus import DCGM_JOB_NAME, PrometheusConfigArtifact
from gideon.host.render.searxng import search_enabled
from gideon.host.render.services import declared_sources
from gideon.host.render.systemd import (
    NIGHTLY_GENERATION_SUITES,
    NIGHTLY_SUITES,
    ArchivePushServiceArtifact,
)
from gideon.host.render.worker import DENSE_QUEUE, GENERATION_STATES, WORKER_JOB_NAME
from gideon.host.site import load_site
from gideon.host.steps.command import INSTALL_HOME
from gideon.host.stores import ROLE_SPECS
from gideon.host.tree import START_HERE_CARD
from gideon.improvement import tally
from gideon.status import attention
from gideon.turn import caller, denial, measures, turnaudit
from gideon.turn.states import State
from gideon.worker import metrics, parsing, reconcile
from gideon.worker.lexical import LEXICAL_QUEUE
from tools.exportboundary import absent_from_export

ROOT = Path(__file__).resolve().parent.parent
SPEC = Path(".scratch/greenfield-spec/spec.md")
EXAMPLE = ROOT / "config/site.example.yaml"
SECOND = ROOT / "tests/fixtures/site/second-office.yaml"
FULL_DN = ROOT / "tests/fixtures/site/dn-groups.yaml"
ESCAPED_DN = ROOT / "tests/fixtures/site/dn-groups-escaping.yaml"
OVERVIEW_TOP_ROW_HEIGHT = 12
CONTAINER_MEMORY_HEIGHT = 22
CONTAINER_SHARE_HEIGHT = 14
OVERVIEW_HOST_KINDS = ((EXAMPLE, False, True), (SECOND, False, False), (EXAMPLE, True, False))


def data_volume_percent(rule: dict[str, Any]) -> int:
    """Read the percent floor from the rendered data-volume math expression."""

    expression = next(item for item in rule["data"] if item["refId"] == "D")["model"]["expression"]
    match = re.match(r"\(\$\{[A-Za-z_][A-Za-z0-9_]*\} < ([0-9]+)\) \|\|", expression)
    if match is None:
        raise AssertionError(f"data-volume math has no percent comparison: {expression}")
    return int(match.group(1))


def inputs(site_path: Path = EXAMPLE, **overrides: object) -> RenderInputs:
    egress = load_egress_allowlist(ROOT / "config/egress.yaml").allowlist
    courts = load_court_map(ROOT / "courts.yaml").court_map
    assert courts is not None
    site = load_site(site_path).config
    lock = load_host_lock(ROOT / "host.lock").lock
    images = load_image_lock(ROOT / "images.lock").lock
    models = load_models_lock(ROOT / "models.lock").lock
    assert site is not None and lock is not None and images is not None and models is not None and egress is not None
    profile = select_profile(models, site.hardware_profile)
    assert isinstance(profile, HardwareProfile)
    templates = test_render.render_templates()
    base = RenderInputs(
        site=site,
        lock=lock,
        images=images,
        facts=HostFacts(("GPU-fictitious-0", "GPU-fictitious-1"), service_gid=4242),
        profile=profile,
        unserved=models.unserved,
        templates=templates,
        release="fixture",
        secrets={},
        checkout="/opt/gideon",
        source_digests=dict.fromkeys(declared_sources(), "sha256:" + "0" * 64),
        egress=egress,
        courts=courts,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


class Ldap(unittest.TestCase):
    def test_both_render_sites_have_one_admin_mapping_and_no_password(self) -> None:
        for site_path in (EXAMPLE, SECOND, FULL_DN):
            with self.subTest(site=site_path.name):
                text = GrafanaLdapArtifact().emit(inputs(site_path))
                document = tomllib.loads(text)
                server = document["servers"][0]
                ldap = load_site(site_path).config
                assert ldap is not None
                config = ldap.auth.ldap
                self.assertEqual(server["host"], config.host)
                self.assertEqual(server["port"], config.port)
                self.assertTrue(server["use_ssl"])
                self.assertEqual(server["root_ca_cert"], "/etc/gideon/ca.pem")
                self.assertEqual(server["bind_dn"], f"{config.bind_user}@{config.host}")
                self.assertEqual(
                    server["bind_password"],
                    "$__file{/run/secrets/ldap_bind_password}",
                )
                self.assertNotIn("password", text.replace("bind_password", ""))
                self.assertEqual(server["search_base_dns"], [config.search_base])
                self.assertEqual(
                    server["attributes"],
                    {
                        "username": "sAMAccountName",
                        "email": "userPrincipalName",
                        "member_of": "memberOf",
                    },
                )
                self.assertEqual(
                    server["group_mappings"],
                    [
                        {
                            "group_dn": config.admins_group_dn,
                            "org_role": "Admin",
                            "grafana_admin": True,
                        }
                    ],
                )

    def test_the_full_dn_site_preserves_its_admins_group(self) -> None:
        text = GrafanaLdapArtifact().emit(inputs(FULL_DN))
        self.assertIn(
            'group_dn = "CN=GIDEON-Admins,OU=Security Groups,DC=ad,DC=test"',
            text,
        )

    def test_escaped_dn_values_round_trip_as_toml_strings(self) -> None:
        text = GrafanaLdapArtifact().emit(inputs(ESCAPED_DN))
        document = tomllib.loads(text)
        group_dn = document["servers"][0]["group_mappings"][0]["group_dn"]
        self.assertEqual(
            group_dn,
            'CN=Last\\, "First",OU=Security Groups,DC=ad,DC=test',
        )


class Provisioning(unittest.TestCase):
    def test_plugins_file_is_empty_and_inside_the_mounted_provisioning_tree(self) -> None:
        artifact = GrafanaPluginsArtifact
        template = (ROOT / "compose" / PLUGINS_TEMPLATE).read_text(encoding="utf-8")
        self.assertIn(artifact, ARTIFACTS)
        self.assertIsInstance(artifact, VerbatimArtifact)
        self.assertEqual(artifact.owners, ("grafana",))
        self.assertEqual(artifact.mode, 0o644)
        for no_gpu in (False, True):
            with self.subTest(no_gpu=no_gpu):
                site_inputs = inputs(no_gpu=no_gpu)
                self.assertTrue(artifact.applies(site_inputs))
                self.assertEqual(artifact.emit(site_inputs), template)
                self.assertEqual(
                    yaml.safe_load(artifact.emit(site_inputs)), {"apiVersion": 1, "apps": []}
                )
                grafana = service_blocks(site_inputs)["grafana"]
                assert isinstance(grafana, dict)
                mounts = [volume.split(":") for volume in grafana["volumes"]]
                source = next(
                    mount[0] for mount in mounts if mount[1] == "/etc/grafana/provisioning"
                )
                rendered_path = Path("/etc/gideon/rendered") / artifact.relative_path
                self.assertTrue(rendered_path.is_relative_to(source))

    def test_datasources_have_fixed_uids_and_file_password(self) -> None:
        document = yaml.safe_load(GrafanaDatasourcesArtifact().emit(inputs()))
        datasources = document["datasources"]
        self.assertEqual([item["uid"] for item in datasources], ["prometheus", "gideon-rows", "loki"])
        self.assertTrue(all(item["editable"] is False for item in datasources))
        self.assertEqual(datasources[0]["url"], "http://prometheus:9090")
        reader, = (spec for spec in ROLE_SPECS if spec.name == "gideon_ro_grafana")
        self.assertEqual(ROWS_ROLE, reader.name)
        self.assertEqual(ROWS_SECRET_NAME, reader.secret_name)
        self.assertEqual(datasources[1]["user"], ROWS_ROLE)
        # The browser's query path reads the database from jsonData alone and
        # refuses every panel without it; only the backend falls back to the
        # top-level key, so the alert rules never showed the gap.
        self.assertEqual(datasources[1]["jsonData"]["database"], "gideon")
        self.assertNotIn("database", datasources[1])
        self.assertEqual(
            datasources[1]["secureJsonData"]["password"],
            f"$__file{{/run/secrets/{ROWS_SECRET_NAME}}}",
        )
        self.assertEqual(datasources[2], {
            "name": "Loki",
            "type": "loki",
            "uid": "loki",
            "access": "proxy",
            "url": "http://loki:3100",
            "editable": False,
        })

    def test_grafana_keeps_admin_access_and_filters_loki_logs_on_every_host(self) -> None:
        for site_path, no_gpu, build_box in OVERVIEW_HOST_KINDS:
            with self.subTest(site=site_path.name, no_gpu=no_gpu):
                site_inputs = inputs(site_path, no_gpu=no_gpu, build_box=build_box)
                ldap = tomllib.loads(GrafanaLdapArtifact().emit(site_inputs))
                self.assertEqual(ldap["servers"][0]["group_mappings"], [{
                    "group_dn": site_inputs.site.auth.ldap.admins_group_dn,
                    "org_role": "Admin",
                    "grafana_admin": True,
                }])
                grafana = service_blocks(site_inputs)["grafana"]
                assert isinstance(grafana, dict)
                environment = grafana["environment"]
                self.assertEqual(environment["GF_SECURITY_ADMIN_USER"], GRAFANA_ADMIN_USER)
                self.assertEqual(
                    environment["GF_SECURITY_ADMIN_PASSWORD__FILE"],
                    "/run/secrets/grafana_admin_password",
                )
                self.assertEqual(environment["GF_LOG_FILTERS"], "tsdb.loki:error")

    def test_no_grafana_file_provisions_teams_or_data_source_permissions(self) -> None:
        for site_path, no_gpu, build_box in OVERVIEW_HOST_KINDS:
            site_inputs = inputs(site_path, no_gpu=no_gpu, build_box=build_box)
            for artifact in ARTIFACTS:
                path = artifact.relative_path
                if not path.startswith("grafana/") or not artifact.applies(site_inputs):
                    continue
                with self.subTest(site=site_path.name, no_gpu=no_gpu, path=path):
                    self.assertNotRegex(path, r"(?i)(?:[/_.-])(?:teams?|permissions?)(?:[/_.-]|$)")
                    text = artifact.emit(site_inputs)
                    document = tomllib.loads(text) if path.endswith(".toml") else yaml.safe_load(text)
                    self.assertNotRegex(
                        json.dumps(document, default=str),
                        r'(?i)"(?:teams?|team[_-]?(?:ids?|uids?)|(?:data[_-]?source[_-]?)?permissions?)"\s*:',
                    )

    def test_no_alert_rule_uses_the_loki_data_source_on_any_host(self) -> None:
        for site_path, no_gpu, build_box in OVERVIEW_HOST_KINDS:
            with self.subTest(site=site_path.name, no_gpu=no_gpu):
                site_inputs = inputs(site_path, no_gpu=no_gpu, build_box=build_box)
                document = yaml.safe_load(GrafanaRulesArtifact().emit(site_inputs))
                self.assertNotIn("loki", _datasource_uids(document))
                for group in document["groups"]:
                    for rule in group["rules"]:
                        for query in rule["data"]:
                            self.assertNotEqual(query["datasourceUid"], "loki", rule["uid"])

    def test_dashboard_provider_is_a_non_editable_file_provider(self) -> None:
        text = GrafanaDashboardsProviderArtifact().emit(inputs())
        self.assertIn("disableDeletion: false", text)
        document = yaml.safe_load(text)
        provider = document["providers"][0]
        self.assertEqual(provider["folder"], "GIDEON")
        self.assertFalse(provider["allowUiUpdates"])
        self.assertEqual(provider["updateIntervalSeconds"], 5)
        self.assertEqual(provider["options"]["path"], DASHBOARDS_MOUNT)


def _datasource_uids(value: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(value, dict):
        datasource = value.get("datasource")
        if isinstance(datasource, dict) and isinstance(datasource.get("uid"), str):
            found.add(datasource["uid"])
        for child in value.values():
            found.update(_datasource_uids(child))
    elif isinstance(value, list):
        for child in value:
            found.update(_datasource_uids(child))
    return found


class Overview(unittest.TestCase):
    def test_top_row_cards_share_height_on_every_host_kind(self) -> None:
        for site_path, no_gpu, build_box in OVERVIEW_HOST_KINDS:
            with self.subTest(site=site_path.name, no_gpu=no_gpu, build_box=build_box):
                dashboard = json.loads(GrafanaOverviewArtifact().emit(
                    inputs(site_path, no_gpu=no_gpu, build_box=build_box)
                ))
                panels = {panel["title"]: panel for panel in dashboard["panels"]}
                for title, x, width in (("Needs attention", 0, 16), (START_HERE_TITLE, 16, 8)):
                    with self.subTest(panel=title):
                        self.assertEqual(
                            panels[title]["gridPos"],
                            {"x": x, "y": 0, "w": width, "h": OVERVIEW_TOP_ROW_HEIGHT},
                        )

    def test_grid_bands_tile_the_overview_without_gaps_or_overlap(self) -> None:
        for site_path, no_gpu, build_box in OVERVIEW_HOST_KINDS:
            with self.subTest(site=site_path.name, no_gpu=no_gpu, build_box=build_box):
                dashboard = json.loads(GrafanaOverviewArtifact().emit(
                    inputs(site_path, no_gpu=no_gpu, build_box=build_box)
                ))
                panels = sorted(
                    dashboard["panels"],
                    key=lambda panel: (panel["gridPos"]["y"], panel["gridPos"]["x"]),
                )
                bottom = 0
                for y, band in groupby(panels, key=lambda panel: panel["gridPos"]["y"]):
                    self.assertEqual(y, bottom)
                    right = 0
                    bottoms = set()
                    for panel in band:
                        pos = panel["gridPos"]
                        self.assertEqual(pos["x"], right, panel["title"])
                        self.assertGreater(pos["w"], 0)
                        self.assertGreater(pos["h"], 0)
                        right += pos["w"]
                        bottoms.add(y + pos["h"])
                    self.assertEqual(right, 24)
                    self.assertEqual(len(bottoms), 1)
                    bottom = bottoms.pop()
                row = next(panel for panel in panels if panel["type"] == "row")
                for left, right_panel in combinations((*panels, *row["panels"]), 2):
                    a = left["gridPos"]
                    b = right_panel["gridPos"]
                    overlap = (
                        a["x"] < b["x"] + b["w"]
                        and b["x"] < a["x"] + a["w"]
                        and a["y"] < b["y"] + b["h"]
                        and b["y"] < a["y"] + a["h"]
                    )
                    self.assertFalse(overlap, (left["title"], right_panel["title"]))
                self.assertEqual(
                    min(panel["gridPos"]["y"] for panel in row["panels"]),
                    row["gridPos"]["y"] + 1,
                )

    def test_no_gpu_start_here_lines_are_a_subsequence_at_the_same_height(self) -> None:
        for site_path in (EXAMPLE, SECOND):
            with self.subTest(site=site_path.name):
                cards = []
                for no_gpu in (False, True):
                    dashboard = json.loads(GrafanaOverviewArtifact().emit(inputs(site_path, no_gpu=no_gpu)))
                    cards.append(next(panel for panel in dashboard["panels"] if panel["title"] == START_HERE_TITLE))
                gpu, no_gpu_card = cards
                self.assertEqual(gpu["gridPos"]["h"], no_gpu_card["gridPos"]["h"])
                gpu_lines = iter(gpu["options"]["content"].splitlines())
                for line in no_gpu_card["options"]["content"].splitlines():
                    self.assertTrue(any(candidate == line for candidate in gpu_lines), line)

    def test_container_memory_legends_show_last_values_without_overrides(self) -> None:
        dashboard = json.loads(GrafanaOverviewArtifact().emit(inputs()))
        row = next(panel for panel in dashboard["panels"] if panel["title"] == HOST_DETAIL_TITLE)
        panels = {panel["title"]: panel for panel in row["panels"]}
        for title in (CONTAINER_MEMORY_TITLE, CONTAINER_SHARE_TITLE):
            with self.subTest(panel=title):
                self.assertEqual(
                    panels[title]["options"]["legend"],
                    {"placement": "right", "displayMode": "table", "calcs": ["lastNotNull"]},
                )
                self.assertEqual(panels[title]["fieldConfig"]["overrides"], [])

    def test_guardrail_trips_use_whole_counts_from_zero_with_filled_bars(self) -> None:
        dashboard = json.loads(GrafanaOverviewArtifact().emit(inputs()))
        panel = next(panel for panel in dashboard["panels"] if panel["title"] == "Guardrail trips")
        defaults = panel["fieldConfig"]["defaults"]
        self.assertEqual(defaults["unit"], "short")
        self.assertEqual(defaults["decimals"], 0)
        self.assertEqual(defaults["min"], 0)
        self.assertEqual(defaults["custom"]["drawStyle"], "bars")
        self.assertGreater(defaults["custom"]["fillOpacity"], 0)

    def test_rendered_overview_has_declared_datasources_and_literal_dollars(self) -> None:
        for no_gpu in (False, True):
            with self.subTest(no_gpu=no_gpu):
                site_inputs = inputs(no_gpu=no_gpu)
                text = GrafanaOverviewArtifact().emit(site_inputs)
                dashboard = json.loads(text)
                self.assertEqual(dashboard["schemaVersion"], 41)
                self.assertEqual(dashboard["uid"], "gideon-overview")
                self.assertNotIn("id", dashboard)
                self.assertEqual(
                    {panel["title"] for panel in dashboard["panels"]},
                    {
                        "Needs attention",
                        START_HERE_TITLE,
                        "Services and probes",
                        FILESYSTEMS_FREE_TITLE,
                        CERTIFICATE_DAYS_LEFT_TITLE,
                        BACKUP_SET_AGE_TITLE,
                        BACKUP_PUSH_AGE_TITLE,
                        PASSING_DRILL_AGE_TITLE,
                        "Last drill result",
                        "Guardrail trips",
                        HOST_DETAIL_TITLE,
                    },
                )
                self.assertEqual(len(dashboard["panels"]), 11)
                row = next(panel for panel in dashboard["panels"] if panel["type"] == "row")
                self.assertEqual(
                    [panel["title"] for panel in row["panels"]],
                    ["Host load", "Host memory", CONTAINER_MEMORY_TITLE, CONTAINER_SHARE_TITLE],
                )
                self.assertTrue(
                    all("id" not in panel for panel in (*dashboard["panels"], *row["panels"]))
                )
                declared = {
                    item["uid"]
                    for item in yaml.safe_load(site_inputs.templates[DATASOURCES_TEMPLATE])[
                        "datasources"
                    ]
                }
                self.assertTrue(_datasource_uids(dashboard) <= declared)
                template_text = (ROOT / "compose" / OVERVIEW_TEMPLATE).read_text(encoding="utf-8")
                for board_text in (text, template_text):
                    self.assertIn("$__timeFilter(at)", board_text)
                    self.assertIn("/^result$/", board_text)
                    self.assertNotIn("$$", board_text)
                template = json.loads(template_text)
                expected = {panel["title"]: panel for panel in template["panels"]}
                rendered = {panel["title"]: panel for panel in dashboard["panels"]}
                self.assertEqual(expected[START_HERE_TITLE]["options"]["content"], "$start_here")
                expected[START_HERE_TITLE]["options"]["content"] = rendered[START_HERE_TITLE][
                    "options"
                ]["content"]
                for title, step_name, description_name, divisor in (
                    (PASSING_DRILL_AGE_TITLE, "drill_threshold", "drill_days", 86400),
                    (BACKUP_SET_AGE_TITLE, "backup_threshold", "backup_hours", 3600),
                    (BACKUP_PUSH_AGE_TITLE, "backup_threshold", "backup_hours", 3600),
                    (FILESYSTEMS_FREE_TITLE, "filesystem_percent", "filesystem_percent", 1),
                    (CERTIFICATE_DAYS_LEFT_TITLE, "certificate_days", "certificate_days", 1),
                ):
                    with self.subTest(no_gpu=no_gpu, panel=title):
                        step = expected[title]["fieldConfig"]["defaults"]["thresholds"]["steps"][-1]
                        value = rendered[title]["fieldConfig"]["defaults"]["thresholds"]["steps"][
                            -1
                        ]["value"]
                        self.assertEqual(step["value"], f"${step_name}")
                        step["value"] = value
                        description = expected[title]["description"]
                        self.assertIn(f"${description_name}", description)
                        expected[title]["description"] = description.replace(
                            f"${description_name}", str(value // divisor)
                        )
                expected_cards = {
                    panel["title"]: panel for panel in expected[HOST_DETAIL_TITLE]["panels"]
                }
                rendered_cards = {
                    panel["title"]: panel for panel in rendered[HOST_DETAIL_TITLE]["panels"]
                }
                for title in (CONTAINER_MEMORY_TITLE, CONTAINER_SHARE_TITLE):
                    for target, filled in zip(
                        expected_cards[title]["targets"], rendered_cards[title]["targets"], strict=True
                    ):
                        self.assertIn("$compose_project", target["expr"])
                        self.assertEqual(
                            filled["expr"], target["expr"].replace("$compose_project", PROJECT_NAME)
                        )
                        target["expr"] = filled["expr"]
                self.assertEqual(dashboard, template)

    def test_overview_refuses_renamed_panel_or_missing_sentinel(self) -> None:
        site_inputs = inputs()
        for title, change, placeholder in (
            (PASSING_DRILL_AGE_TITLE, "title", "drill_threshold"),
            (PASSING_DRILL_AGE_TITLE, "description", "drill_days"),
            (BACKUP_SET_AGE_TITLE, "step", "backup_threshold"),
            (BACKUP_PUSH_AGE_TITLE, "description", "backup_hours"),
            (FILESYSTEMS_FREE_TITLE, "step", "filesystem_percent"),
            (CERTIFICATE_DAYS_LEFT_TITLE, "description", "certificate_days"),
            (HOST_DETAIL_TITLE, "title", "compose_project"),
            (CONTAINER_SHARE_TITLE, "title", "compose_project"),
            (CONTAINER_MEMORY_TITLE, "expr", "compose_project"),
        ):
            with self.subTest(panel=title, change=change):
                template = json.loads(site_inputs.templates[OVERVIEW_TEMPLATE])
                panels = template["panels"]
                if title in (CONTAINER_MEMORY_TITLE, CONTAINER_SHARE_TITLE):
                    panels = next(
                        panel for panel in panels if panel["title"] == HOST_DETAIL_TITLE
                    )["panels"]
                panel = next(panel for panel in panels if panel["title"] == title)
                if change == "title":
                    panel["title"] = "Fictitious renamed card"
                elif change == "step":
                    panel["fieldConfig"]["defaults"]["thresholds"]["steps"][-1][
                        "value"
                    ] = "fictitious"
                elif change == "expr":
                    panel["targets"][0]["expr"] = panel["targets"][0]["expr"].replace(
                        f"${placeholder}", "fictitious"
                    )
                else:
                    panel["description"] = panel["description"].replace(
                        f"${placeholder}", "fictitious"
                    )
                altered = replace(
                    site_inputs,
                    templates={**site_inputs.templates, OVERVIEW_TEMPLATE: json.dumps(template)},
                )
                with self.assertRaisesRegex(
                    ValueError, rf"{re.escape(OVERVIEW_TEMPLATE)}.*{placeholder}"
                ):
                    GrafanaOverviewArtifact().emit(altered)

    def test_alert_list_selects_page_instances_by_class(self) -> None:
        for site_path, no_gpu, build_box in OVERVIEW_HOST_KINDS:
            with self.subTest(site=site_path.name, no_gpu=no_gpu, build_box=build_box):
                dashboard = json.loads(GrafanaOverviewArtifact().emit(
                    inputs(site_path, no_gpu=no_gpu, build_box=build_box)
                ))
                panel = dashboard["panels"][0]
                self.assertEqual(panel["type"], "alertlist")
                self.assertEqual(panel["title"], "Needs attention")
                self.assertEqual(panel["gridPos"], {"x": 0, "y": 0, "w": 16, "h": OVERVIEW_TOP_ROW_HEIGHT})
                self.assertNotIn("datasource", panel)
                options = panel["options"]
                self.assertEqual(
                    {key: value for key, value in options.items() if key != "alertInstanceLabelFilter"},
                    {
                        "viewMode": "list",
                        "groupMode": "default",
                        "groupBy": [],
                        "maxItems": 20,
                        "sortOrder": 5,
                        "dashboardAlerts": False,
                        "alertName": "",
                        "showInstances": True,
                        "showInactiveAlerts": False,
                        "stateFilter": {
                            "firing": True,
                            "pending": False,
                            "noData": True,
                            "normal": False,
                            "error": True,
                            "recovering": False,
                        },
                    },
                )
                self.assertIn("alertInstanceLabelFilter", options)
                label_filter = options["alertInstanceLabelFilter"]
                self.assertTrue(label_filter.startswith("{") and label_filter.endswith("}"))
                clauses = label_filter[1:-1].split(",")
                self.assertEqual(len(clauses), 1)
                matchers = []
                for clause in clauses:
                    match = re.fullmatch(r'\s*([a-z_]+)\s*(!?=)\s*"([^"]+)"\s*', clause)
                    self.assertIsNotNone(match)
                    assert match is not None
                    matchers.append(match.groups())
                self.assertEqual(
                    set(matchers),
                    {("class", "=", attention.PAGE_CLASS)},
                )

    def test_start_here_links_follow_applicable_registered_boards(self) -> None:
        registered = tuple(
            artifact
            for artifact in ARTIFACTS
            if artifact.relative_path.startswith("grafana/dashboards/")
            and artifact.name != GrafanaOverviewArtifact.name
        )
        self.assertEqual(FRONT_DOOR_BOARDS, registered)
        for site_path, no_gpu in ((EXAMPLE, False), (SECOND, False), (EXAMPLE, True)):
            with self.subTest(site=site_path.name, no_gpu=no_gpu):
                site_inputs = inputs(site_path, no_gpu=no_gpu)
                panel = json.loads(GrafanaOverviewArtifact().emit(site_inputs))["panels"][1]
                self.assertEqual(panel["type"], "text")
                self.assertEqual(panel["title"], "Start here")
                self.assertEqual(panel["gridPos"], {"x": 16, "y": 0, "w": 8, "h": OVERVIEW_TOP_ROW_HEIGHT})
                self.assertNotIn("datasource", panel)
                self.assertEqual(panel["options"]["mode"], "markdown")
                content = panel["options"]["content"]
                links = re.findall(r"(?m)^- \[([^]]+)\]\(([^)]+)\)$", content)
                expected = []
                for board in FRONT_DOOR_BOARDS:
                    if board.applies(site_inputs):
                        document = json.loads((ROOT / "compose" / board.template_paths[0]).read_text(encoding="utf-8"))
                        expected.append((document["title"], GRAFANA_SUB_PATH + "d/" + document["uid"]))
                self.assertEqual(links, expected)
                self.assertEqual(len(links), 3 if no_gpu else 7)
                for board in (GrafanaRetrievalArtifact, GrafanaGenerationArtifact):
                    document = json.loads(board.emit(site_inputs))
                    link = (document["title"], GRAFANA_SUB_PATH + "d/" + document["uid"])
                    self.assertEqual(link in links, not no_gpu)
                self.assertFalse(GRAFANA_SILENCES_ROUTE.startswith("/"))
                self.assertTrue(GRAFANA_SUB_PATH.endswith("/"))
                self.assertFalse(GRAFANA_SUB_PATH.endswith("//"))
                silences_path = GRAFANA_SUB_PATH + GRAFANA_SILENCES_ROUTE
                silences_lines = [
                    line for line in content.splitlines() if f"]({silences_path})" in line
                ]
                self.assertEqual(len(silences_lines), 1)
                self.assertIn("[silence the rule that would page]", silences_lines[0])
                self.assertFalse(silences_lines[0].startswith("- "))
                self.assertNotIn("target=", silences_lines[0])
                self.assertIn(str(INSTALL_HOME / START_HERE_CARD), content)
                export_link = re.search(r'<a href="([^"]+)" target="_blank">([^<]+)</a>', content)
                self.assertIsNotNone(export_link)
                assert export_link is not None
                self.assertEqual(
                    export_link.group(1),
                    PUBLIC_REPOSITORY_URL + "/blob/vfixture/" + START_HERE_CARD,
                )
                self.assertEqual(
                    export_link.group(1),
                    f"{export_tree_url(site_inputs.release)}/{START_HERE_CARD}",
                )
                self.assertEqual(export_link.group(2), "in the public export at this release")
                self.assertEqual(content.count('target="_blank"'), 1)
                self.assertTrue(all('target=' not in line for line in content.splitlines() if line.startswith("- [")))

    def test_filesystem_panel_has_three_paged_mountpoints_and_shared_threshold(self) -> None:
        """The Overview filesystem panel follows the page rule."""

        dashboard = json.loads(GrafanaOverviewArtifact().emit(inputs()))
        panel = next(panel for panel in dashboard["panels"] if panel["title"] == FILESYSTEMS_FREE_TITLE)
        targets = panel["targets"]
        expected_mountpoints = {"/", "/var/lib/docker", "/data"}
        self.assertEqual(panel["type"], "bargauge")
        self.assertEqual(len(targets), 3)
        self.assertEqual({target["legendFormat"] for target in targets}, expected_mountpoints)
        expression_pattern = re.compile(
            r'100 \* node_filesystem_avail_bytes\{mountpoint="([^"]+)"\}'
            r' / node_filesystem_size_bytes\{mountpoint="([^"]+)"\}'
        )
        for target in targets:
            with self.subTest(mountpoint=target["legendFormat"]):
                expression = expression_pattern.fullmatch(target["expr"])
                self.assertIsNotNone(expression)
                assert expression is not None
                self.assertEqual(expression.groups(), (target["legendFormat"], target["legendFormat"]))
                self.assertTrue(target["instant"])
                self.assertFalse(target["range"])

        rules = yaml.safe_load(GrafanaRulesArtifact().emit(inputs()))
        by_uid = {rule["uid"]: rule for group in rules["groups"] for rule in group["rules"]}
        paged_mountpoints: set[str] = set()
        for uid in ("gideon-data-volume-low", "gideon-host-filesystem-low"):
            expression = by_uid[uid]["data"][0]["model"]["expr"]
            matchers = re.findall(r'mountpoint(?:=|=~)"([^"]+)"', expression)
            self.assertEqual(len(matchers), 2)
            self.assertEqual(matchers[0], matchers[1])
            paged_mountpoints.update(matchers[0].split("|"))
        self.assertEqual(expected_mountpoints, paged_mountpoints)
        data_rule = by_uid["gideon-data-volume-low"]
        data_threshold = data_volume_percent(data_rule)
        green_step = next(
            step
            for step in panel["fieldConfig"]["defaults"]["thresholds"]["steps"]
            if step["color"] == "green"
        )
        self.assertEqual(panel["fieldConfig"]["defaults"]["unit"], "percent")
        self.assertEqual(panel["fieldConfig"]["defaults"]["min"], 0)
        self.assertEqual(panel["fieldConfig"]["defaults"]["max"], 100)
        self.assertEqual(panel["options"]["orientation"], "horizontal")
        self.assertEqual(green_step["value"], data_threshold)

    def test_backup_cards_show_latest_age_and_drill_result(self) -> None:
        for site_path in (EXAMPLE, SECOND):
            with self.subTest(site=site_path.name):
                site_inputs = inputs(site_path)
                panels = {
                    panel["title"]: panel
                    for panel in json.loads(GrafanaOverviewArtifact().emit(site_inputs))["panels"]
                }
                rules = {
                    rule["uid"]: rule
                    for group in yaml.safe_load(GrafanaRulesArtifact().emit(site_inputs))["groups"]
                    for rule in group["rules"]
                }
                for title, kind, rule_uid in (
                    ("Backup set age", "backup_run", "gideon-backup-set-overdue"),
                    ("Backup push age", "backup_push", "gideon-push-overdue"),
                    (PASSING_DRILL_AGE_TITLE, "backup_drill", "gideon-drill-overdue"),
                ):
                    with self.subTest(panel=title):
                        panel = panels[title]
                        rule = rules[rule_uid]
                        condition = next(item for item in rule["data"] if item["refId"] == rule["condition"])
                        threshold = condition["model"]["conditions"][0]["evaluator"]["params"][0]
                        self.assertEqual(panel["type"], "stat")
                        self.assertEqual(panel["targets"][0]["format"], "table")
                        sql = panel["targets"][0]["rawSql"]
                        self.assertIn("now() - max(at)", sql)
                        self.assertIn(f"kind = '{kind}'", sql)
                        if kind == "backup_run":
                            self.assertIn("detail->>'phase' = 'applied'", sql)
                        if kind == "backup_drill":
                            rule_sql = rule["data"][0]["model"]["rawSql"]
                            drill_filter = "WHERE kind = 'backup_drill' AND detail->>'result' = 'pass'"
                            self.assertIn(drill_filter, sql)
                            self.assertIn(drill_filter, rule_sql)
                            self.assertEqual(panel["fieldConfig"]["defaults"]["unit"], "s")
                            self.assertIn(f"Under {threshold // 86400} days", panel["description"])
                            self.assertIn("docs/runbooks/observability.md §4.", panel["description"])
                        self.assertEqual(
                            panel["fieldConfig"]["defaults"]["thresholds"]["steps"],
                            [{"color": "green", "value": None}, {"color": "red", "value": threshold}],
                        )
                        self.assertEqual(panel["options"]["colorMode"], "value")
                        self.assertEqual(panel["options"]["graphMode"], "none")
                        self.assertEqual(panel["options"]["textMode"], "value")

                for title, column in (
                    ("Backup set age", 0),
                    ("Backup push age", 6),
                    (PASSING_DRILL_AGE_TITLE, 12),
                    ("Last drill result", 18),
                ):
                    with self.subTest(panel=title):
                        self.assertEqual(panels[title]["gridPos"], {"h": 7, "w": 6, "x": column, "y": OVERVIEW_TOP_ROW_HEIGHT + 18})

                drill = panels["Last drill result"]
                self.assertEqual(drill["targets"][0]["format"], "table")
                self.assertIn("detail->>'result' AS result", drill["targets"][0]["rawSql"])
                self.assertEqual(drill["options"]["reduceOptions"]["fields"], "/^result$/")
                self.assertEqual(drill["options"]["colorMode"], "value")
                self.assertEqual(drill["options"]["graphMode"], "none")
                self.assertEqual(drill["options"]["textMode"], "value")
                mappings = drill["fieldConfig"]["defaults"]["mappings"]
                self.assertEqual(len(mappings), 1)
                self.assertEqual(mappings[0]["type"], "value")
                self.assertEqual(mappings[0]["options"]["pass"]["color"], "green")
                self.assertEqual(mappings[0]["options"]["failed"]["color"], "red")

    def test_coloured_cards_take_each_line_from_their_page_rule(self) -> None:
        """Each graded Overview measure changes colour at its rendered page line."""

        self.assertNotEqual(
            inputs(EXAMPLE).site.backup.drill_interval,
            inputs(SECOND).site.backup.drill_interval,
        )
        for site_path in (EXAMPLE, SECOND):
            for no_gpu in (False, True):
                site_inputs = inputs(site_path, no_gpu=no_gpu)
                panels = {
                    panel["title"]: panel
                    for panel in json.loads(GrafanaOverviewArtifact().emit(site_inputs))["panels"]
                }
                rules = {
                    rule["uid"]: rule
                    for group in yaml.safe_load(GrafanaRulesArtifact().emit(site_inputs))["groups"]
                    for rule in group["rules"]
                }
                for title, rule_uid, colour, evaluator_type, divisor in (
                    (BACKUP_SET_AGE_TITLE, "gideon-backup-set-overdue", "red", "gt", 1),
                    (BACKUP_PUSH_AGE_TITLE, "gideon-push-overdue", "red", "gt", 1),
                    (PASSING_DRILL_AGE_TITLE, "gideon-drill-overdue", "red", "gt", 1),
                    (FILESYSTEMS_FREE_TITLE, "gideon-data-volume-low", "green", "lt", 1),
                    (FILESYSTEMS_FREE_TITLE, "gideon-host-filesystem-low", "green", "lt", 1),
                    (CERTIFICATE_DAYS_LEFT_TITLE, "gideon-tls-expiring", "green", "lt", 86400),
                ):
                    with self.subTest(
                        site=site_path.name, no_gpu=no_gpu, panel=title, rule=rule_uid
                    ):
                        panel = panels[title]
                        rule = rules[rule_uid]
                        if rule_uid == "gideon-data-volume-low":
                            line = data_volume_percent(rule)
                        else:
                            condition = next(
                                item for item in rule["data"] if item["refId"] == rule["condition"]
                            )
                            evaluator = condition["model"]["conditions"][0]["evaluator"]
                            self.assertEqual(evaluator["type"], evaluator_type)
                            line = evaluator["params"][0]
                        steps = panel["fieldConfig"]["defaults"]["thresholds"]["steps"]
                        self.assertEqual(steps[-1], {"color": colour, "value": line // divisor})
                        self.assertEqual(
                            steps[0],
                            {"color": "green" if colour == "red" else "red", "value": None},
                        )
                        if title in (BACKUP_SET_AGE_TITLE, BACKUP_PUSH_AGE_TITLE):
                            self.assertIn(f"Under {line // 3600} hours", panel["description"])
                        elif title == PASSING_DRILL_AGE_TITLE:
                            self.assertIn(f"Under {line // 86400} days", panel["description"])
                        elif title == FILESYSTEMS_FREE_TITLE:
                            self.assertIn(f"{line} percent free", panel["description"])
                        else:
                            self.assertIn(f"{line // divisor} days or more", panel["description"])
                            expression = rule["data"][0]["model"]["expr"]
                            self.assertEqual(
                                panel["targets"][0]["expr"],
                                f"floor(({expression}) / {divisor})",
                            )
                            self.assertEqual(panel["fieldConfig"]["defaults"]["decimals"], 0)

    def test_service_tiles_cover_every_rendered_down_rule_job(self) -> None:
        """A rendered scrape or probe job appears in the tiles and has a page rule."""

        for site_path, no_gpu in ((EXAMPLE, False), (SECOND, False), (EXAMPLE, True)):
            with self.subTest(site=site_path.name, no_gpu=no_gpu):
                site_inputs = inputs(site_path, no_gpu=no_gpu)
                panels = json.loads(GrafanaOverviewArtifact().emit(site_inputs))["panels"]
                panel = next(item for item in panels if item["title"] == "Services and probes")
                self.assertEqual(panel["gridPos"], {"h": 11, "w": 24, "x": 0, "y": OVERVIEW_TOP_ROW_HEIGHT})
                self.assertEqual(panel["type"], "stat")
                self.assertEqual(panel["options"]["colorMode"], "background")
                self.assertEqual(panel["options"]["graphMode"], "none")
                self.assertEqual(panel["options"]["textMode"], "value_and_name")
                # Grafana's automatic size shrinks a name to unreadable across many tiles.
                self.assertGreaterEqual(panel["options"]["text"]["titleSize"], 14)
                self.assertEqual(
                    [(target["expr"], target["legendFormat"]) for target in panel["targets"]],
                    [("up", "{{job}}"), ("probe_success", "{{job}} probe"), ("pg_up", "{{job}} database")],
                )
                self.assertTrue(all(target["instant"] and not target["range"] for target in panel["targets"]))
                mappings = panel["fieldConfig"]["defaults"]["mappings"]
                self.assertEqual(len(mappings), 1)
                self.assertEqual(mappings[0]["type"], "value")
                self.assertEqual(
                    {key: (value["text"], value["color"]) for key, value in mappings[0]["options"].items()},
                    {"1": ("up", "green"), "0": ("down", "red")},
                )

                jobs = yaml.safe_load(PrometheusConfigArtifact().emit(site_inputs))[
                    "scrape_configs"
                ]
                scrape_jobs = {job["job_name"] for job in jobs}
                self.assertIn(WORKER_JOB_NAME, scrape_jobs)
                probe_jobs = {
                    job["job_name"] for job in jobs if job.get("metrics_path") == "/probe"
                }
                rules = {
                    rule["uid"]: rule
                    for group in yaml.safe_load(GrafanaRulesArtifact().emit(site_inputs))["groups"]
                    for rule in group["rules"]
                }
                target_down = rules["gideon-target-down"]["data"][0]["model"]["expr"]
                excluded = set(re.findall(r'job!="([^"]+)"', target_down))
                self.assertRegex(target_down, r'^min by \(job, instance\) \(up\{job!="[^"]+"\}\) == bool 0$')
                self.assertEqual(rules["gideon-target-down"]["labels"]["class"], "page")
                self.assertEqual(excluded & scrape_jobs, {ENGINE_JOB_NAME} if not no_gpu else set())
                for job in excluded & scrape_jobs:
                    with self.subTest(job=job):
                        self.assertEqual(
                            rules["gideon-engine-down"]["data"][0]["model"]["expr"],
                            f'up{{job="{job}"}} == bool 0',
                        )
                        self.assertEqual(rules["gideon-engine-down"]["labels"]["class"], "page")
                probe_rule_jobs = []
                for rule in rules.values():
                    expression = rule["data"][0]["model"].get("expr", "")
                    match = re.fullmatch(r'probe_success\{job="([^"]+)"\} == bool 0', expression)
                    if match:
                        probe_rule_jobs.append(match.group(1))
                        self.assertEqual(rule["labels"]["class"], "page")
                self.assertEqual(len(probe_rule_jobs), len(set(probe_rule_jobs)))
                self.assertEqual(set(probe_rule_jobs), probe_jobs)
                self.assertEqual(rules["gideon-postgres-down"]["data"][0]["model"]["expr"], "pg_up == bool 0")

    def test_collapsed_row_holds_host_detail_and_grid_positions(self) -> None:
        """A collapsed row saves its children at their absolute open positions."""

        self.assertEqual(CONTAINER_MEMORY_HEIGHT, CONTAINER_SHARE_HEIGHT + 8)
        for site_path, no_gpu in ((EXAMPLE, False), (SECOND, False), (EXAMPLE, True)):
            with self.subTest(site=site_path.name, no_gpu=no_gpu):
                site_inputs = inputs(site_path, no_gpu=no_gpu)
                overview = json.loads(GrafanaOverviewArtifact().emit(site_inputs))
                row = next(item for item in overview["panels"] if item["type"] == "row")
                self.assertEqual(row["title"], HOST_DETAIL_TITLE)
                self.assertNotIn("$", row["title"])
                self.assertTrue(row["collapsed"])
                self.assertEqual(row["gridPos"], {"h": 1, "w": 24, "x": 0, "y": OVERVIEW_TOP_ROW_HEIGHT + 32})
                self.assertEqual(
                    [panel["title"] for panel in row["panels"]],
                    ["Host load", "Host memory", CONTAINER_MEMORY_TITLE, CONTAINER_SHARE_TITLE],
                )
                self.assertEqual(
                    [panel["gridPos"] for panel in row["panels"]],
                    [
                        {"h": 8, "w": 6, "x": 0, "y": OVERVIEW_TOP_ROW_HEIGHT + 33},
                        {"h": 8, "w": 6, "x": 6, "y": OVERVIEW_TOP_ROW_HEIGHT + 33},
                        {"h": CONTAINER_MEMORY_HEIGHT, "w": 12, "x": 12, "y": OVERVIEW_TOP_ROW_HEIGHT + 33},
                        {"h": CONTAINER_SHARE_HEIGHT, "w": 12, "x": 0, "y": OVERVIEW_TOP_ROW_HEIGHT + 41},
                    ],
                )
                for panel in row["panels"]:
                    self.assertIn("docs/runbooks/observability.md §4", panel["description"])
                    self.assertTrue(panel["description"].strip())
                for artifact in ARTIFACTS:
                    if not artifact.relative_path.startswith("grafana/dashboards/") or not artifact.applies(site_inputs):
                        continue
                    board = json.loads(artifact.emit(site_inputs))
                    for item in board["panels"]:
                        if item["type"] == "row" and item.get("collapsed") and item.get("panels"):
                            with self.subTest(board=board["uid"], row=item["title"]):
                                self.assertEqual(
                                    item["panels"][0]["gridPos"]["y"],
                                    item["gridPos"]["y"] + 1,
                                )

    def test_container_memory_filters_project_usage_and_shares_of_positive_limits(self) -> None:
        for site_path, no_gpu, build_box in OVERVIEW_HOST_KINDS:
            with self.subTest(site=site_path.name, no_gpu=no_gpu, build_box=build_box):
                site_inputs = inputs(site_path, no_gpu=no_gpu, build_box=build_box)
                dashboard = json.loads(GrafanaOverviewArtifact().emit(site_inputs))
                row = next(panel for panel in dashboard["panels"] if panel["title"] == HOST_DETAIL_TITLE)
                panels = {panel["title"]: panel for panel in row["panels"]}
                usage = panels[CONTAINER_MEMORY_TITLE]
                share = panels[CONTAINER_SHARE_TITLE]
                for panel in (usage, share):
                    self.assertEqual(panel["type"], "timeseries")
                    self.assertEqual(panel["datasource"], {"type": "prometheus", "uid": "prometheus"})
                    self.assertEqual(len(panel["targets"]), 1)
                    self.assertEqual(panel["targets"][0]["refId"], "A")
                    self.assertEqual(panel["targets"][0]["legendFormat"], "{{name}}")
                    self.assertNotIn("$compose_project", panel["targets"][0]["expr"])
                project = f'{{container_label_com_docker_compose_project="{PROJECT_NAME}"}}'
                registry = '{name="gideon-registry"}'
                working_set = "container_memory_working_set_bytes"
                limit = "container_spec_memory_limit_bytes"
                selected_usage = f"{working_set}{project} or {working_set}{registry}"
                selected_limit = f"{limit}{project} or {limit}{registry}"
                usage_expr = usage["targets"][0]["expr"]
                self.assertEqual(usage_expr, f"sum by (name) ({selected_usage})")
                self.assertNotIn(limit, usage_expr)
                self.assertEqual(usage["fieldConfig"]["defaults"]["unit"], "bytes")
                self.assertEqual(
                    share["targets"][0]["expr"],
                    f"{usage_expr} / sum by (name) (({selected_limit}) > 0)",
                )
                defaults = share["fieldConfig"]["defaults"]
                self.assertEqual(defaults["unit"], "percentunit")
                self.assertEqual(defaults["min"], 0)
                self.assertEqual(defaults["max"], 1)

    def test_trip_panels_use_their_own_boards_and_source_filters(self) -> None:
        overview = json.loads(GrafanaOverviewArtifact().emit(inputs()))
        evaluation = json.loads(GrafanaEvalArtifact.emit(inputs()))
        self.assertNotIn("Last eval trip", {panel["title"] for panel in overview["panels"]})
        for board, title, source in (
            (overview, "Guardrail trips", "user"),
            (evaluation, "Last eval trip", "eval"),
        ):
            with self.subTest(board=board["uid"], panel=title):
                panel = next(panel for panel in board["panels"] if panel["title"] == title)
                target = panel["targets"][0]
                self.assertEqual(panel["datasource"]["uid"], "gideon-rows")
                self.assertIn("guardrail_trips", target["rawSql"])
                self.assertIn(f"source = '{source}'", target["rawSql"])
        # Day buckets sit at midnight, outside the board's six-hour default
        # range after 06:00; the count panel carries its own thirty-day range.
        self.assertEqual(
            next(panel for panel in overview["panels"] if panel["title"] == "Guardrail trips")[
                "timeFrom"
            ],
            "30d",
        )
        self.assertEqual(
            next(panel for panel in evaluation["panels"] if panel["title"] == "Last eval trip")[
                "options"
            ]["colorMode"],
            "none",
        )

    def test_verbatim_artifact_emits_its_template_without_expansion(self) -> None:
        artifact = VerbatimArtifact(
            name="example",
            relative_path="example.txt",
            template_path=BACKUP_TEMPLATE,
        )
        self.assertEqual(artifact.emit(inputs()), inputs().templates[BACKUP_TEMPLATE])


class Alerting(unittest.TestCase):
    def test_reconcile_rule_matches_complete_worker_reads_and_liveness_period(self) -> None:
        self.assertEqual(RECONCILE_RUNS_METRIC, metrics.RECONCILE_RUNS_METRIC)
        snapshot = owuitables.build_snapshot([], [], [], [])
        measures = reconcile.ReconcileMeasures()
        measures.finish(reconcile.plan(snapshot, [], {}, set()), reconcile.Counts(), snapshot.dropped_rows)
        body = metrics.format_metrics([], None, 1, parsing.ParseMeasures().snapshot(), measures.snapshot())
        runs = [line for line in body.splitlines() if line.startswith(f"{RECONCILE_RUNS_METRIC}{{")]
        self.assertEqual(
            [line for line in runs if line.endswith(" 1")],
            [f'{RECONCILE_RUNS_METRIC}{{outcome="{RECONCILE_COMPLETE_OUTCOME}",reason=""}} 1'],
        )
        self.assertEqual(sum(f'outcome="{RECONCILE_COMPLETE_OUTCOME}"' in line for line in runs), 1)
        self.assertEqual(RECONCILE_WINDOW_MINUTES * 60, 20 * reconcile.INTERVAL_SECONDS)
        groups = yaml.safe_load(GrafanaRulesArtifact().emit(inputs()))["groups"]
        [target] = [rule for group in groups for rule in group["rules"] if rule["uid"] == "gideon-target-down"]
        self.assertEqual(target["for"], f"{RECONCILE_WINDOW_MINUTES}m")

    def test_frontend_reconcile_stalled_pages_on_every_host(self) -> None:
        minutes = RECONCILE_WINDOW_MINUTES
        series = f'{RECONCILE_RUNS_METRIC}{{job="{WORKER_JOB_NAME}",outcome="{RECONCILE_COMPLETE_OUTCOME}"}}'
        for site_path, no_gpu, build_box in (*OVERVIEW_HOST_KINDS, (EXAMPLE, False, False), (SECOND, False, True)):
            with self.subTest(site=site_path.name, no_gpu=no_gpu, build_box=build_box):
                groups = yaml.safe_load(GrafanaRulesArtifact().emit(
                    inputs(site_path, no_gpu=no_gpu, build_box=build_box),
                ))["groups"]
                [(group_name, rule)] = [
                    (group["name"], rule) for group in groups for rule in group["rules"]
                    if rule["uid"] == "gideon-frontend-reconcile-stalled"
                ]
                self.assertEqual(group_name, "metrics")
                self.assertEqual(rule["title"], "Frontend reconcile stalled")
                self.assertEqual(rule["labels"], {"class": "page"})
                self.assertEqual(rule["for"], "0s")
                self.assertEqual(rule["noDataState"], "OK")
                self.assertEqual(rule["execErrState"], "OK")
                self.assertFalse(rule["isPaused"])
                self.assertEqual(rule["annotations"]["runbook"], "docs/runbooks/observability.md §4")
                self.assertIn(f"{minutes} minutes", rule["annotations"]["summary"])
                query, threshold = rule["data"]
                self.assertEqual(query["datasourceUid"], "prometheus")
                self.assertTrue(query["model"]["instant"])
                self.assertEqual(query["relativeTimeRange"], {"from": minutes * 60, "to": 0})
                self.assertEqual(
                    query["model"]["expr"],
                    f"sum(increase({series}[{minutes}m])) "
                    f'and on() (up{{job="{WORKER_JOB_NAME}"}} == 1) '
                    f"and on() {series} offset {minutes}m",
                )
                self.assertEqual(rule["condition"], threshold["refId"])
                self.assertEqual(threshold["model"]["type"], "threshold")
                self.assertEqual(threshold["model"]["expression"], query["refId"])
                [condition] = threshold["model"]["conditions"]
                self.assertEqual(condition["evaluator"], {"type": "lt", "params": [1]})

    def test_upload_deadline_rule_counts_hits_on_every_host(self) -> None:
        migration = (ROOT / "migrations/0080_upload_deadline_hits.sql").read_text(encoding="utf-8")
        [table] = re.findall(r"CREATE TABLE IF NOT EXISTS (\w+) \(", migration)
        self.assertEqual(UPLOAD_DEADLINE_HITS_TABLE, table)
        self.assertGreater(UPLOAD_DEADLINE_WINDOW_MINUTES * 60, DEADLINE_SECONDS)
        for site_path, no_gpu, build_box in OVERVIEW_HOST_KINDS:
            with self.subTest(site=site_path.name, no_gpu=no_gpu, build_box=build_box):
                groups = yaml.safe_load(GrafanaRulesArtifact().emit(
                    inputs(site_path, no_gpu=no_gpu, build_box=build_box),
                ))["groups"]
                [(group_name, rule)] = [
                    (group["name"], rule) for group in groups for rule in group["rules"]
                    if rule["uid"] == "gideon-upload-deadline-hit"
                ]
                self.assertEqual(group_name, "rows")
                self.assertEqual(rule["title"], "Upload deadline hit")
                self.assertEqual(rule["labels"], {"class": "page"})
                self.assertEqual(rule["for"], "0s")
                self.assertEqual(rule["noDataState"], "OK")
                self.assertEqual(rule["execErrState"], "OK")
                self.assertFalse(rule["isPaused"])
                self.assertEqual(rule["annotations"]["runbook"], "docs/runbooks/observability.md §4")
                self.assertIn("{{ $values.B.Value }}", rule["annotations"]["summary"])
                self.assertIn(f"{UPLOAD_DEADLINE_WINDOW_MINUTES} minutes", rule["annotations"]["summary"])
                self.assertEqual(rule["condition"], "C")
                self.assertEqual([step["refId"] for step in rule["data"]], ["A", "B", "C"])
                query, reduce, threshold = rule["data"]
                self.assertEqual(query["datasourceUid"], "gideon-rows")
                self.assertEqual(query["model"]["datasource"], {"type": "postgres", "uid": "gideon-rows"})
                self.assertEqual(query["model"]["format"], "table")
                self.assertTrue(query["model"]["rawQuery"])
                self.assertEqual(query["model"]["rawSql"].strip(), (
                    f"SELECT count(*) AS value\nFROM {UPLOAD_DEADLINE_HITS_TABLE}\n"
                    f"WHERE at >= now() - interval '{UPLOAD_DEADLINE_WINDOW_MINUTES} minutes'"
                ))
                self.assertEqual(reduce["model"]["type"], "reduce")
                self.assertEqual(reduce["model"]["expression"], "A")
                self.assertEqual(reduce["model"]["reducer"], "last")
                self.assertEqual(threshold["model"]["type"], "threshold")
                self.assertEqual(threshold["model"]["expression"], "B")
                self.assertEqual(threshold["model"]["conditions"][0]["evaluator"], {"type": "gt", "params": [0]})

    def test_matter_unowned_pages_per_id_and_office_delete_date_on_every_host(self) -> None:
        for site_path, no_gpu, build_box in OVERVIEW_HOST_KINDS:
            with self.subTest(site=site_path.name, no_gpu=no_gpu, build_box=build_box):
                site_inputs = inputs(site_path, no_gpu=no_gpu, build_box=build_box)
                groups = yaml.safe_load(GrafanaRulesArtifact().emit(site_inputs))["groups"]
                [(group_name, rule)] = [
                    (group["name"], rule) for group in groups for rule in group["rules"]
                    if rule["uid"] == "gideon-matter-unowned"
                ]
                self.assertEqual(group_name, "rows")
                self.assertEqual(rule["title"], "Matter unowned")
                self.assertEqual(rule["labels"], {"class": "page"})
                self.assertEqual(rule["for"], "0s")
                self.assertEqual(rule["noDataState"], "OK")
                self.assertEqual(rule["execErrState"], "Alerting")
                self.assertFalse(rule["isPaused"])
                self.assertEqual(rule["annotations"]["runbook"], "docs/runbooks/observability.md §4")
                self.assertEqual(rule["condition"], "C")
                self.assertEqual([step["refId"] for step in rule["data"]], ["A", "B", "C"])
                query, reduce, threshold = rule["data"]
                self.assertEqual(query["datasourceUid"], "gideon-rows")
                model = query["model"]
                self.assertEqual(model["datasource"], {"type": "postgres", "uid": "gideon-rows"})
                self.assertEqual(model["format"], "table")
                self.assertTrue(model["rawQuery"])
                # The id, date and hold identify an instance. Its age changes in place.
                sql = " ".join(model["rawSql"].split())
                matters, standing = sql.split(" UNION ALL ")
                self.assertEqual(matters, (
                    "SELECT kb_id::text AS kb_id, "
                    f"to_char(expires_at AT TIME ZONE '{site_inputs.site.office.timezone}', 'YYYY-MM-DD') AS delete_date, "
                    "CASE WHEN held_since IS NOT NULL THEN 'held' ELSE '' END AS hold, "
                    "greatest(0, floor(extract(epoch FROM (now() - unowned_since)) / 86400))::bigint AS value "
                    "FROM public.unowned_matters"
                ))
                self.assertEqual(standing, "SELECT '', '', '', -1 AS value")
                self.assertEqual(reduce["model"]["type"], "reduce")
                self.assertEqual(reduce["model"]["expression"], "A")
                self.assertEqual(reduce["model"]["reducer"], "last")
                self.assertEqual(threshold["model"]["type"], "threshold")
                self.assertEqual(threshold["model"]["expression"], "B")
                condition, = threshold["model"]["conditions"]
                self.assertEqual(condition["evaluator"], {"type": "gt", "params": [-1]})
                self.assertEqual(rule["annotations"]["summary"], (
                    '{{ if $labels.kb_id }}Matter {{ $labels.kb_id }} — days unowned: '
                    '{{ printf "%.0f" $values.B.Value }}, '
                    '{{ if $labels.hold }}held: would otherwise be deleted{{ else }}delete date:{{ end }} '
                    '{{ $labels.delete_date }} '
                    '{{- else }}The unowned matters cannot be read{{ end }}'
                ))

    def test_conflicts_wall_incident_rule_follows_api_host_mode(self) -> None:
        uid = "gideon-conflicts-wall-incident"
        for site_path, no_gpu, build_box in OVERVIEW_HOST_KINDS:
            with self.subTest(site=site_path.name, no_gpu=no_gpu):
                groups = yaml.safe_load(GrafanaRulesArtifact().emit(
                    inputs(site_path, no_gpu=no_gpu, build_box=build_box),
                ))["groups"]
                matches = [(group["name"], rule) for group in groups for rule in group["rules"] if rule["uid"] == uid]
                if no_gpu:
                    self.assertEqual(matches, [])
                    continue
                [(group_name, rule)] = matches
                self.assertEqual(group_name, "rows")
                self.assertEqual(rule["title"], "Conflicts-wall incident")
                self.assertEqual(rule["for"], "0s")
                self.assertEqual(rule["noDataState"], "OK")
                self.assertEqual(rule["execErrState"], "Alerting")
                self.assertFalse(rule["isPaused"])
                self.assertEqual(rule["labels"], {"class": "page", "incident": "true"})
                self.assertEqual(rule["annotations"]["runbook"], "docs/runbooks/observability.md §4")
                summary = rule["annotations"]["summary"]
                self.assertEqual(re.findall(r"\{\{-?\s*(.*?)\s*\}\}", summary), [
                    "if $labels.run_id", "$labels.reason", "$labels.run_id", "$labels.kb_ids", "else", "end",
                ])
                self.assertIn("The conflicts-wall incident rows cannot be read", summary)
                self.assertEqual(rule["condition"], "C")
                self.assertEqual([step["refId"] for step in rule["data"]], ["A", "B", "C"])
                query, reduce, threshold = rule["data"]
                self.assertEqual(query["datasourceUid"], "gideon-rows")
                self.assertEqual(query["model"]["datasource"], {"type": "postgres", "uid": "gideon-rows"})
                self.assertEqual(query["model"]["format"], "table")
                self.assertTrue(query["model"]["rawQuery"])
                self.assertEqual(reduce["model"]["type"], "reduce")
                self.assertEqual(reduce["model"]["expression"], "A")
                self.assertEqual(reduce["model"]["reducer"], "last")
                self.assertEqual(threshold["model"]["type"], "threshold")
                self.assertEqual(threshold["model"]["expression"], "B")
                self.assertEqual(threshold["model"]["conditions"][0]["evaluator"], {"type": "gt", "params": [0]})

    def test_conflicts_wall_incident_query_reads_denial_rows_within_window(self) -> None:
        groups = yaml.safe_load(GrafanaRulesArtifact().emit(inputs()))["groups"]
        rows = next(group for group in groups if group["name"] == "rows")
        rule = next(rule for rule in rows["rules"] if rule["uid"] == "gideon-conflicts-wall-incident")
        sql = rule["data"][0]["model"]["rawSql"]
        projection, clauses = sql.split("\nFROM audit_log AS a\n")
        where, standing_row = clauses.strip().split("\nUNION ALL\n")
        self.assertEqual(where, (
            f"WHERE a.kind = '{CONFLICTS_WALL_DENIAL_KIND}' "
            f"AND a.at >= now() - interval '{INCIDENT_WINDOW_DAYS} days'"
        ))
        self.assertEqual(standing_row, "SELECT '', '', '', 0 AS value")
        self.assertEqual(re.findall(r"\bAS (\w+)(?=,|\n|$)", projection), ["run_id", "reason", "kb_ids", "value"])
        self.assertIn("a.run_id::text AS run_id", projection)
        self.assertIn("1 AS value", projection)
        self.assertNotRegex(sql, r"\b(?:user_id|chat_id|claim|failure|failures|session_reply)\b")

        [reason_key] = re.findall(r"a\.detail->>'(\w+)' AS reason", projection)
        [kb_column] = re.findall(r"unnest\(a\.(\w+)\)", projection)
        self.assertEqual(reason_key, "reason")
        self.assertEqual(kb_column, "kb_ids")
        self.assertEqual(re.findall(r"kb_id ~ '([^']+)'", projection), [KNOWLEDGE_BASE_ID_PATTERN] * 2)
        self.assertIn(" || ' withheld'", projection)
        self.assertEqual(CONFLICTS_WALL_DENIAL_KIND, denial.DENIAL_KIND)
        self.assertNotEqual(CONFLICTS_WALL_DENIAL_KIND, turnaudit.TURN_KIND)
        kb_ids = (str(uuid.uuid4()), "matter-smith-2026")
        for reason in get_args(caller.DenialReason.__value__):
            with self.subTest(reason=reason):
                row = denial.build_row(caller.Denial(reason, None, None, kb_ids, ()), "user", None)
                self.assertEqual(row.kind, CONFLICTS_WALL_DENIAL_KIND)
                self.assertEqual(row.detail[reason_key], reason)
                self.assertEqual(getattr(row, kb_column), kb_ids)

    def test_knowledge_base_id_pattern_accepts_lowercase_canonical_uuid(self) -> None:
        kb_id = uuid.uuid4()
        self.assertRegex(str(kb_id), KNOWLEDGE_BASE_ID_PATTERN)
        for rejected in ("matter-smith-2026", "ABCDEFAB-1234-4ABC-8DEF-123456ABCDEF", kb_id.hex):
            with self.subTest(rejected=rejected):
                self.assertNotRegex(rejected, KNOWLEDGE_BASE_ID_PATTERN)

    def test_archive_pages_follow_build_box_mode_record_kind_threshold_and_service(self) -> None:
        service_name = Path(ArchivePushServiceArtifact.relative_path).name
        archive_uids = {"gideon-archive-push-overdue", "gideon-archive-push-failed"}
        for site_path, no_gpu, build_box in (
            (EXAMPLE, False, True), (SECOND, False, True),
            (EXAMPLE, False, False), (SECOND, False, False), (EXAMPLE, True, False),
        ):
            with self.subTest(site=site_path.name, no_gpu=no_gpu, build_box=build_box):
                document = yaml.safe_load(GrafanaRulesArtifact().emit(
                    inputs(site_path, no_gpu=no_gpu, build_box=build_box),
                ))
                rules = {rule["uid"]: rule for group in document["groups"] for rule in group["rules"]}
                self.assertEqual(set(rules) & archive_uids, archive_uids if build_box else set())
                if not build_box:
                    continue
                overdue, failed = (rules[uid] for uid in ("gideon-archive-push-overdue", "gideon-archive-push-failed"))
                self.assertEqual(overdue["title"], "Archive push overdue")
                self.assertEqual(overdue["condition"], "C")
                query = overdue["data"][0]["model"]["rawSql"]
                self.assertEqual(re.findall(r"WHERE kind = '([^']+)'", query), [ARCHIVE_AUDIT_KIND])
                self.assertEqual(
                    overdue["data"][-1]["model"]["conditions"][0]["evaluator"]["params"],
                    [ARCHIVE_PUSH_OVERDUE_SECONDS],
                )
                self.assertEqual(overdue["noDataState"], "Alerting")
                self.assertEqual(overdue["execErrState"], "Alerting")
                self.assertEqual(failed["title"], "Archive push failed")
                expression = failed["data"][0]["model"]["expr"]
                self.assertEqual(
                    re.findall(r'node_systemd_unit_state\{name="([^"]+)",state="failed"\}', expression),
                    [service_name],
                )
                self.assertEqual(failed["noDataState"], "OK")
                self.assertEqual(failed["execErrState"], "OK")
                for rule, group_name in ((overdue, "rows"), (failed, "metrics")):
                    self.assertEqual(next(group["name"] for group in document["groups"] if rule in group["rules"]), group_name)
                    self.assertEqual(rule["labels"], {"class": "page"})
                    self.assertEqual(rule["annotations"]["runbook"], "docs/runbooks/observability.md §4")
                    self.assertEqual(rule["for"], "0s")

    def test_page_message_body_lives_in_its_own_template(self) -> None:
        site_inputs = inputs()
        body = site_inputs.templates[PAGE_MESSAGE_TEMPLATE]
        contact_points = site_inputs.templates[CONTACT_POINTS_TEMPLATE]
        rendered = yaml.safe_load(GrafanaContactPointsArtifact().emit(site_inputs))
        page_message = rendered["contactPoints"][0]["receivers"][0]["settings"]["message"]
        self.assertEqual(body, page_message.replace(export_tree_url(site_inputs.release), "$export_tree_url"))
        self.assertEqual(contact_points.count("$page_message"), 3)
        contact_lines = {line.strip() for line in contact_points.splitlines()}
        self.assertEqual(contact_lines.intersection(body.splitlines()), set())

    def test_contact_point_uses_each_sites_recipients_and_subject(self) -> None:
        for site_path, no_gpu in (
            (EXAMPLE, False), (SECOND, False), (EXAMPLE, True), (SECOND, True)
        ):
            with self.subTest(site=site_path.name, no_gpu=no_gpu):
                site_inputs = inputs(site_path, no_gpu=no_gpu)
                text = GrafanaContactPointsArtifact().emit(site_inputs)
                document = yaml.safe_load(text)
                contact = document["contactPoints"][0]
                receiver = contact["receivers"][0]
                self.assertEqual(
                    [item["name"] for item in document["contactPoints"]],
                    ["page", "nudge", "upstream", "incident", "heartbeat"],
                )
                self.assertEqual(contact["name"], "page")
                self.assertEqual(receiver["uid"], "page-email")
                self.assertEqual(receiver["type"], "email")
                self.assertEqual(
                    receiver["settings"]["addresses"],
                    ";".join(site_inputs.site.alerts.recipients),
                )
                self.assertTrue(receiver["settings"]["singleEmail"])
                self.assertEqual(
                    receiver["settings"]["subject"],
                    f"[GIDEON {site_inputs.site.office.short_name}] {{{{ .Status | toUpper }}}}: {{{{ .CommonLabels.alertname }}}}",
                )
                page_message = receiver["settings"]["message"]
                self.assertEqual(
                    {action.strip() for action in re.findall(r"\{\{(.*?)\}\}", page_message)},
                    {
                        "range .Alerts",
                        ".Status | toUpper",
                        ".Labels.alertname",
                        ".Annotations.summary",
                        "with .Annotations.runbook",
                        ".",
                        "end",
                    },
                )
                self.assertNotIn(".Values", page_message)
                self.assertNotIn("URL", page_message)
                message_lines = page_message.rstrip("\n").splitlines()
                self.assertTrue(message_lines[0].endswith("{{ with .Annotations.runbook }}"))
                self.assertEqual(
                    message_lines[1],
                    f"{export_tree_url(site_inputs.release)}/{{{{ . }}}}{{{{ end }}}}",
                )
                self.assertNotIn("(runbook:", page_message)
                self.assertEqual(
                    message_lines[-1],
                    "What to do: on the box, run gideon status; the full steps are in the runbook named above.",
                )
                self.assertEqual(message_lines[-2], "{{ end }}")
                recipients = ";".join(site_inputs.site.alerts.recipients)
                page_text = (
                    "apiVersion: 1\ncontactPoints:\n"
                    "  - orgId: 1\n    name: page\n    receivers:\n"
                    "      - uid: page-email\n        type: email\n        settings:\n"
                    f'          addresses: "{recipients}"\n'
                    "          singleEmail: true\n"
                    f'          subject: "[GIDEON {site_inputs.site.office.short_name}] '
                    '{{ .Status | toUpper }}: {{ .CommonLabels.alertname }}"\n'
                    "          message: |\n"
                    "            {{ range .Alerts }}{{ .Status | toUpper }}: {{ .Labels.alertname }}: "
                    "{{ .Annotations.summary }}{{ with .Annotations.runbook }}\n"
                    f"            {export_tree_url(site_inputs.release)}/{{{{ . }}}}{{{{ end }}}}\n"
                    "            {{ end }}\n"
                    "            What to do: on the box, run gideon status; "
                    "the full steps are in the runbook named above.\n"
                )
                self.assertEqual(text.split("  - orgId: 1\n    name: nudge", 1)[0], page_text)

                nudge = document["contactPoints"][1]
                self.assertEqual(nudge["orgId"], 1)
                self.assertEqual(nudge["name"], "nudge")
                self.assertEqual(len(nudge["receivers"]), 1)
                nudge_receiver = nudge["receivers"][0]
                self.assertEqual(nudge_receiver["uid"], "nudge-email")
                self.assertEqual(nudge_receiver["type"], "email")
                self.assertTrue(nudge_receiver["disableResolveMessage"])
                settings = nudge_receiver["settings"]
                self.assertEqual(settings["addresses"], ";".join(site_inputs.site.alerts.recipients))
                self.assertTrue(settings["singleEmail"])
                self.assertEqual(settings["subject"], f"[GIDEON {site_inputs.site.office.short_name}] Proposals waiting")
                message = settings["message"]
                self.assertEqual(
                    message,
                    "Proposals waiting on this box: {{ (index .Alerts 0).Values.B }}\n"
                    "Rated answers waiting for review: {{ (index .Alerts 0).Values.E }}\n"
                    "Read them with gideon proposals.\n",
                )
                self.assertEqual(
                    [expression.strip() for expression in re.findall(r"{{(.*?)}}", message)],
                    ["(index .Alerts 0).Values.B", "(index .Alerts 0).Values.E"],
                )
                self.assertNotIn(".Values.C", message)
                self.assertNotIn(".Labels", message)
                self.assertNotIn(".Annotations", message)

                upstream = document["contactPoints"][2]
                self.assertEqual(upstream["orgId"], 1)
                self.assertEqual(upstream["name"], "upstream")
                self.assertEqual(len(upstream["receivers"]), 1)
                upstream_receiver = upstream["receivers"][0]
                self.assertEqual(upstream_receiver["uid"], "upstream-email")
                self.assertEqual(upstream_receiver["type"], "email")
                self.assertTrue(upstream_receiver["disableResolveMessage"])
                self.assertEqual(upstream_receiver["settings"], receiver["settings"])

                incident = document["contactPoints"][3]
                self.assertEqual(incident["orgId"], 1)
                self.assertEqual(len(incident["receivers"]), 1)
                incident_receiver = incident["receivers"][0]
                self.assertEqual(incident_receiver["uid"], "incident-email")
                self.assertEqual(incident_receiver["type"], "email")
                self.assertIs(incident_receiver["disableResolveMessage"], True)
                self.assertEqual(incident_receiver["settings"], {
                    "addresses": receiver["settings"]["addresses"],
                    "singleEmail": True,
                    "subject": receiver["settings"]["subject"] + "{{ with .GroupLabels.reason }}: {{ . }}{{ end }}",
                    "message": page_message,
                })

                heartbeat = document["contactPoints"][4]
                self.assertEqual(heartbeat["orgId"], 1)
                self.assertEqual(heartbeat["name"], "heartbeat")
                self.assertEqual(len(heartbeat["receivers"]), 1)
                heartbeat_receiver = heartbeat["receivers"][0]
                self.assertEqual(heartbeat_receiver["uid"], "heartbeat-email")
                self.assertEqual(heartbeat_receiver["type"], "email")
                self.assertTrue(heartbeat_receiver["disableResolveMessage"])
                settings = heartbeat_receiver["settings"]
                self.assertEqual(settings["addresses"], ";".join(site_inputs.site.alerts.recipients))
                self.assertTrue(settings["singleEmail"])
                self.assertEqual(settings["subject"], f"[GIDEON {site_inputs.site.office.short_name}] Channel heartbeat")
                self.assertNotIn("FIRING", settings["subject"])
                self.assertEqual(
                    settings["message"],
                    "The alert engine and the mail path are alive: this is the Saturday heartbeat "
                    f"from the GIDEON box at {site_inputs.site.office.short_name}.\n"
                    "Nothing is owed. A Saturday without this email is the alarm; the start-here "
                    "card's weekly section says what to do then.\n",
                )
                self.assertNotIn("{{", settings["message"])
                self.assertNotIn("What to do:", settings["message"])

    def test_policy_and_time_interval_use_the_site_timezone(self) -> None:
        for site_path, no_gpu, build_box in OVERVIEW_HOST_KINDS:
            with self.subTest(site=site_path.name, no_gpu=no_gpu):
                site_inputs = inputs(site_path, no_gpu=no_gpu, build_box=build_box)
                policy = yaml.safe_load(GrafanaPoliciesArtifact().emit(site_inputs))["policies"][0]
                self.assertEqual(len(policy["routes"]), 4)
                child = policy["routes"][0]
                self.assertEqual(policy["receiver"], "page")
                self.assertEqual(policy["group_by"], ["alertname"])
                self.assertEqual(policy["group_wait"], "30s")
                self.assertEqual(policy["group_interval"], "5m")
                self.assertEqual(child["receiver"], "heartbeat")
                self.assertEqual(child["object_matchers"], [["heartbeat", "=", "true"]])
                self.assertEqual(child["repeat_interval"], "6d")
                self.assertEqual(child["active_time_intervals"], ["saturday-morning"])
                self.assertFalse(child["continue"])
                nudge_route = policy["routes"][1]
                self.assertEqual(nudge_route["receiver"], "nudge")
                self.assertEqual(nudge_route["object_matchers"], [["nudge", "=", "true"]])
                self.assertEqual(nudge_route["repeat_interval"], "6d")
                self.assertEqual(nudge_route["active_time_intervals"], ["monday-morning"])
                self.assertFalse(nudge_route["continue"])
                upstream_route = policy["routes"][2]
                self.assertEqual(upstream_route["receiver"], "upstream")
                self.assertEqual(upstream_route["object_matchers"], [["upstream", "=", "true"]])
                self.assertEqual(upstream_route["group_by"], ["alertname", "source"])
                self.assertEqual(upstream_route["repeat_interval"], UPSTREAM_REPEAT)
                self.assertNotIn("active_time_intervals", upstream_route)
                self.assertFalse(upstream_route["continue"])
                self.assertEqual(policy["routes"][3], {
                    "receiver": "incident",
                    "object_matchers": [["incident", "=", "true"]],
                    "group_by": ["alertname", "reason"],
                    "repeat_interval": INCIDENT_REPEAT,
                    "continue": False,
                })
                contacts = yaml.safe_load(GrafanaContactPointsArtifact().emit(site_inputs))["contactPoints"]
                self.assertLessEqual(
                    {route["receiver"] for route in [policy, *policy["routes"]]},
                    {contact["name"] for contact in contacts},
                )
                # `muteTimes` is the provisioning key for time intervals; a
                # route uses one as an active window, not only as a mute.
                intervals = yaml.safe_load(GrafanaTimeIntervalsArtifact().emit(site_inputs))["muteTimes"]
                self.assertEqual([item["name"] for item in intervals], ["saturday-morning", "monday-morning"])
                interval = intervals[0]
                entry = interval["time_intervals"][0]
                self.assertEqual(entry["weekdays"], ["saturday"])
                self.assertEqual(entry["times"], [{"start_time": "08:00", "end_time": "09:00"}])
                self.assertEqual(entry["location"], site_inputs.site.office.timezone)
                monday = intervals[1]["time_intervals"][0]
                self.assertEqual(monday["weekdays"], ["monday"])
                self.assertEqual(monday["times"], [{"start_time": "08:00", "end_time": "09:00"}])
                self.assertEqual(monday["location"], site_inputs.site.office.timezone)

    def test_search_room_pages_use_fresh_room_and_independent_reading_health_on_every_host(self) -> None:
        for path, no_gpu, build_box in (
            (EXAMPLE, False, False), (EXAMPLE, False, True), (SECOND, False, False),
            (SECOND, False, True), (EXAMPLE, True, False),
        ):
            with self.subTest(site=path.name, no_gpu=no_gpu, build_box=build_box):
                site_inputs = inputs(path, no_gpu=no_gpu, build_box=build_box)
                groups = yaml.safe_load(GrafanaRulesArtifact().emit(site_inputs))["groups"]
                rows = next(group for group in groups if group["name"] == "rows")
                rules = {rule["uid"]: rule for rule in rows["rules"]}
                for uid, title, state, comparison, threshold in (
                    ("gideon-search-room-low", "Search room low", "OK", "lt", SEARCH_ROOM_LOW_PERCENT),
                    ("gideon-search-room-reading-stale", "Search room reading stale", "Alerting", "gt", 0),
                ):
                    rule = rules[uid]
                    self.assertEqual(rule["title"], title)
                    self.assertEqual(rule["labels"], {"class": "page"})
                    self.assertEqual(rule["annotations"]["runbook"], "docs/runbooks/observability.md §4")
                    self.assertTrue(rule["annotations"]["summary"])
                    self.assertFalse(rule["isPaused"])
                    self.assertEqual(rule["for"], "0s")
                    self.assertEqual(rule["noDataState"], state)
                    self.assertEqual(rule["execErrState"], state)
                    query, reduce, condition = rule["data"]
                    self.assertEqual(query["datasourceUid"], "gideon-rows")
                    self.assertEqual(query["model"]["datasource"], {"type": "postgres", "uid": "gideon-rows"})
                    self.assertEqual(reduce["model"]["expression"], query["refId"])
                    self.assertEqual(condition["model"]["expression"], reduce["refId"])
                    self.assertEqual(rule["condition"], condition["refId"])
                    self.assertEqual(condition["model"]["conditions"][0]["evaluator"], {
                        "type": comparison, "params": [threshold],
                    })
                    sql = " ".join(query["model"]["rawSql"].split())
                    self.assertIn("FROM public.search_room", sql)
                    self.assertIn("read_at IS NOT NULL AND", sql)
                    self.assertIn("valid_until > statement_timestamp()", sql)
                low = rules["gideon-search-room-low"]["data"][0]["model"]["rawSql"]
                self.assertIn(
                    "COALESCE(100.0 * public.room_left(r) / NULLIF(r.ceiling_chunks - r.margin_chunks, 0), 0)",
                    " ".join(low.split()),
                )
                self.assertNotRegex(low, r"reserved_chunks|matters_points|other_points")
                stale = rules["gideon-search-room-reading-stale"]["data"][0]["model"]["rawSql"]
                self.assertNotIn("room_left", stale)
                self.assertIn("CASE WHEN EXISTS", stale)
                self.assertIn("THEN 0 ELSE 1 END", stale)

    def test_rules_have_expected_groups_thresholds_and_states(self) -> None:
        expected_uids = {
            "gideon-backup-set-overdue",
            "gideon-push-overdue",
            "gideon-drill-overdue",
            "gideon-drill-failed",
            "gideon-search-room-low",
            "gideon-search-room-reading-stale",
            "gideon-backup-unit-failed",
            "gideon-timer-unit-failed",
            "gideon-target-down",
            "gideon-postgres-down",
            "gideon-ingress-probe-failing",
            "gideon-frontend-probe-failing",
            "gideon-opensearch-probe-failing",
            "gideon-frontend-reconcile-stalled",
            "gideon-systemd-collector-failed",
            "gideon-data-volume-low",
            "gideon-host-filesystem-low",
            "gideon-tls-expiring",
            "gideon-driver-drift",
            "gideon-engine-down",
            "gideon-memory-under-profile",
            "gideon-gpu-count-under-profile",
            "gideon-heartbeat",
            "gideon-proposals-waiting",
            "gideon-api-probe-failing",
            "gideon-rerank-timeouts",
            "gideon-turn-slo-breach",
            "gideon-search-unavailable",
            "gideon-audit-row-unconfirmed",
            "gideon-nightly-run-failed",
            "gideon-nightly-run-aborted",
            "gideon-nightly-run-overdue",
            "gideon-matter-unowned",
            "gideon-conflicts-wall-incident",
            "gideon-upload-deadline-hit",
        }
        for site_path, build_box in (
            (EXAMPLE, False),
            (EXAMPLE, True),
            (SECOND, False),
            (SECOND, True),
        ):
            with self.subTest(site=site_path.name, build_box=build_box):
                site_inputs = inputs(site_path, build_box=build_box)
                document = yaml.safe_load(GrafanaRulesArtifact().emit(site_inputs))
                groups = document["groups"]
                self.assertEqual([group["name"] for group in groups], ["rows", "metrics"])
                rules = {rule["uid"]: rule for group in groups for rule in group["rules"]}
                # The search probe's rule exists only where SearXNG does (web.search on).
                search_rule = {"gideon-search-probe-failing"} if search_enabled(site_inputs) else set()
                expected_host_rule = {
                    "gideon-host-unit-inactive", "gideon-archive-push-overdue", "gideon-archive-push-failed",
                    UPSTREAM_RULE_UID,
                } if build_box else set()
                self.assertEqual(set(rules), expected_uids | expected_host_rule | search_rule)
                if search_rule:
                    self.assertIn('probe_success{job="search"}', rules["gideon-search-probe-failing"]["data"][0]["model"]["expr"])
                self.assertIn(
                    f'probe_success{{job="{API_JOB_NAME}"}}',
                    rules["gideon-api-probe-failing"]["data"][0]["model"]["expr"],
                )
                for rule in rules.values():
                    self.assertIn(rule["condition"], {item["refId"] for item in rule["data"]})
                    self.assertFalse(rule["isPaused"])
                    if rule["uid"] == "gideon-proposals-waiting":
                        self.assertEqual(rule["labels"], {"class": "dashboard", "nudge": "true"})
                        self.assertEqual(rule["annotations"]["runbook"], "docs/runbooks/observability.md §10")
                    elif rule["uid"] == "gideon-heartbeat":
                        self.assertEqual(rule["title"], "Channel heartbeat")
                        self.assertEqual(rule["labels"], {"class": "dashboard", "heartbeat": "true"})
                        self.assertEqual(rule["annotations"], {
                            "summary": "The alert engine and the mail path are alive",
                            "runbook": "docs/runbooks/observability.md §4",
                        })
                    else:
                        self.assertEqual(rule["labels"]["class"], "page")
                        self.assertIn("docs/runbooks/observability.md §4", rule["annotations"]["runbook"])
                    for item in rule["data"]:
                        self.assertIn(item["datasourceUid"], {"prometheus", "gideon-rows", "__expr__"})
                self.assertEqual(
                    rules["gideon-drill-overdue"]["data"][-1]["model"]["conditions"][0]["evaluator"]["params"][0],
                    DRILL_MAX_GAP_DAYS[site_inputs.site.backup.drill_interval] * 86400
                    + 259200,
                )
                for uid in (
                    "gideon-timer-unit-failed",
                    "gideon-target-down",
                    "gideon-postgres-down",
                    "gideon-ingress-probe-failing",
                    "gideon-frontend-probe-failing",
                ):
                    self.assertEqual(rules[uid]["for"], "10m")
                if build_box:
                    self.assertEqual(rules["gideon-host-unit-inactive"]["for"], "10m")
                # Silence is a page only through target-down: a scrape target
                # that vanishes (or a Prometheus that cannot answer) is that
                # rule's condition, and every other metric rule's no-data case
                # is one of those targets being gone.
                self.assertEqual(rules["gideon-target-down"]["noDataState"], "Alerting")
                self.assertEqual(rules["gideon-target-down"]["execErrState"], "Alerting")
                # The engine's own page: five minutes clears the measured
                # plain-restart and cold-recreate timings and is half the
                # core-service window; Target down leaves the engine to it.
                engine_rule = rules["gideon-engine-down"]
                self.assertEqual(engine_rule["for"], "5m")
                self.assertEqual(engine_rule["noDataState"], "OK")
                self.assertEqual(engine_rule["execErrState"], "OK")
                self.assertEqual(
                    next(
                        group["name"]
                        for group in groups
                        if engine_rule in group["rules"]
                    ),
                    "metrics",
                )
                self.assertEqual(
                    engine_rule["data"][0]["model"]["expr"],
                    f'up{{job="{ENGINE_JOB_NAME}"}} == bool 0',
                )
                self.assertIn(
                    f'up{{job!="{ENGINE_JOB_NAME}"}}',
                    rules["gideon-target-down"]["data"][0]["model"]["expr"],
                )
                # The one blind spot silence would open — the node exporter up
                # while its systemd collector fails — is its own ten-minute page.
                self.assertEqual(rules["gideon-systemd-collector-failed"]["for"], "10m")
                self.assertIn(
                    'node_scrape_collector_success{collector="systemd"}',
                    rules["gideon-systemd-collector-failed"]["data"][0]["model"]["expr"],
                )
                for uid in (
                    "gideon-backup-unit-failed",
                    "gideon-timer-unit-failed",
                    "gideon-postgres-down",
                    "gideon-ingress-probe-failing",
                    "gideon-frontend-probe-failing",
                    "gideon-systemd-collector-failed",
                    "gideon-data-volume-low",
                    "gideon-host-filesystem-low",
                    "gideon-tls-expiring",
                    "gideon-heartbeat",
                ):
                    self.assertEqual(rules[uid]["noDataState"], "OK")
                    self.assertEqual(rules[uid]["execErrState"], "OK")
                if build_box:
                    self.assertEqual(rules["gideon-host-unit-inactive"]["noDataState"], "OK")
                    self.assertEqual(rules["gideon-host-unit-inactive"]["execErrState"], "OK")
                for uid in (
                    "gideon-backup-set-overdue",
                    "gideon-push-overdue",
                    "gideon-drill-overdue",
                    "gideon-drill-failed",
                ):
                    self.assertEqual(rules[uid]["noDataState"], "Alerting")
                    self.assertEqual(rules[uid]["execErrState"], "Alerting")

    def test_timer_services_have_one_failed_state_rule_unless_paged_from_rows(self) -> None:
        excluded = {
            "gideon-eval-nightly.service",
            "gideon-registry.service",
            "gideon-docker-user.service",
        }
        for site_path, no_gpu, build_box in (
            (EXAMPLE, False, True),
            (EXAMPLE, False, False),
            (EXAMPLE, True, False),
            (SECOND, False, False),
        ):
            with self.subTest(site=site_path.name, no_gpu=no_gpu, build_box=build_box):
                rendered = render_all(test_render.inputs(site_path, no_gpu=no_gpu, build_box=build_box))
                timer_services = set()
                rendered_services = set()
                for path, artifact in rendered.by_path.items():
                    if not path.startswith("systemd/"):
                        continue
                    unit = Path(path)
                    if unit.suffix == ".timer":
                        override = re.search(r"(?m)^[ \t]*Unit[ \t]*=[ \t]*(\S+)", artifact.content)
                        timer_services.add(override[1] if override else unit.with_suffix(".service").name)
                    elif unit.suffix == ".service":
                        rendered_services.add(unit.name)
                self.assertEqual(rendered_services, timer_services)
                self.assertIn("gideon-attention-count.service", timer_services)
                self.assertIn("gideon-matters-switch.service", timer_services)

                alerting_documents = (
                    yaml.safe_load(artifact.content)
                    for path, artifact in rendered.by_path.items()
                    if path.startswith("grafana/provisioning/alerting/") and path.endswith(".yaml")
                )
                rules = (
                    rule
                    for document in alerting_documents
                    for group in document.get("groups", [])
                    for rule in group["rules"]
                )
                failed_rules: list[tuple[str, list[str]]] = []
                for rule in rules:
                    matchers = []
                    selectors = (
                        labels
                        for item in rule["data"]
                        for labels in re.findall(
                            r"\bnode_systemd_unit_state\s*\{([^}]*)\}", item["model"].get("expr", ""),
                        )
                    )
                    for labels in selectors:
                        if not re.search(r'(?:^|,)\s*state\s*=\s*"failed"\s*(?:,|$)', labels):
                            continue
                        matcher = re.search(r'(?:^|,)\s*name\s*(=~?)\s*("(?:\\.|[^"\\])*")', labels)
                        self.assertIsNotNone(matcher, rule["uid"])
                        assert matcher is not None
                        name = json.loads(matcher[2])
                        matchers.append(re.escape(name) if matcher[1] == "=" else name)
                    if matchers:
                        failed_rules.append((rule["uid"], matchers))

                for service in sorted(timer_services | excluded):
                    matching_rules = [
                        uid
                        for uid, matchers in failed_rules
                        if any(re.fullmatch(pattern, service) for pattern in matchers)
                    ]
                    self.assertEqual(len(matching_rules), int(service not in excluded), (service, matching_rules))
                    if service in ("gideon-attention-count.service", "gideon-matters-switch.service"):
                        self.assertEqual(matching_rules, ["gideon-timer-unit-failed"])

    def test_timer_failure_query_bridges_retries_and_clears_on_success_by_name(self) -> None:
        rendered = render_all(test_render.inputs())
        sync_timer = rendered.by_path["systemd/gideon-announcements-sync.timer"].content
        self.assertRegex(sync_timer, r"(?m)^OnCalendar=\*-\*-\* \*:\*:\d{2} \S+$")
        sync_period_minutes = 1

        document = yaml.safe_load(rendered.by_path[GrafanaRulesArtifact.relative_path].content)
        metrics = next(group for group in document["groups"] if group["name"] == "metrics")
        rule = next(rule for rule in metrics["rules"] if rule["uid"] == "gideon-timer-unit-failed")
        self.assertEqual(rule["condition"], "B")
        query = next(item for item in rule["data"] if item["refId"] == "A")
        self.assertEqual(query["datasourceUid"], "prometheus")
        self.assertIs(query["model"]["instant"], True)
        threshold = next(item for item in rule["data"] if item["refId"] == rule["condition"])["model"]
        self.assertEqual(threshold["type"], "threshold")
        self.assertEqual(threshold["expression"], query["refId"])
        self.assertEqual(threshold["conditions"][0]["evaluator"], {"type": "gt", "params": [0]})

        windowed_state = r'max by \(name\) \(max_over_time\(node_systemd_unit_state\{name=~"'
        match = re.fullmatch(
            rf'(?P<failed>{windowed_state}(?P<names>[^"]+)",state="failed"\}}\[(?P<failed_minutes>\d+)m\]\)\))'
            rf' \* \(\({windowed_state}(?P=names)",state="inactive"\}}\[(?P<inactive_minutes>\d+)m\]\)\)'
            r' or (?P=failed) \* 0\) == bool 0\)',
            query["model"]["expr"],
        )
        self.assertIsNotNone(match, query["model"]["expr"])
        assert match is not None
        self.assertGreater(int(match["failed_minutes"]), sync_period_minutes)
        self.assertGreaterEqual(int(match["inactive_minutes"]), sync_period_minutes)
        self.assertIn("{{ $labels.name }}", rule["annotations"]["summary"])
        self.assertEqual(rule["annotations"]["runbook"], "docs/runbooks/observability.md §4")
        self.assertEqual(rule["labels"], {"class": "page"})

    def test_every_dashboard_rule_label_has_a_noncontinuing_route(self) -> None:
        for site_path, no_gpu in ((EXAMPLE, False), (SECOND, False), (EXAMPLE, True)):
            with self.subTest(site=site_path.name, no_gpu=no_gpu):
                site_inputs = inputs(site_path, no_gpu=no_gpu)
                groups = yaml.safe_load(GrafanaRulesArtifact().emit(site_inputs))["groups"]
                policy = yaml.safe_load(GrafanaPoliciesArtifact().emit(site_inputs))["policies"][0]
                self.assertEqual(policy["receiver"], "page")
                for group in groups:
                    for rule in group["rules"]:
                        if rule["labels"]["class"] == "page":
                            continue
                        for label, value in rule["labels"].items():
                            if label == "class":
                                continue
                            with self.subTest(rule=rule["uid"], label=label):
                                self.assertTrue(
                                    any(
                                        [label, "=", value] in route["object_matchers"]
                                        and route["continue"] is False
                                        for route in policy["routes"]
                                    )
                                )

    def test_proposals_rule_uses_the_newest_tally_count_and_reduced_value(self) -> None:
        for site_path, no_gpu in ((EXAMPLE, False), (SECOND, False), (EXAMPLE, True)):
            with self.subTest(site=site_path.name, no_gpu=no_gpu):
                groups = yaml.safe_load(
                    GrafanaRulesArtifact().emit(inputs(site_path, no_gpu=no_gpu))
                )["groups"]
                rows = next(group for group in groups if group["name"] == "rows")
                rule = next(
                    item for item in rows["rules"]
                    if item["uid"] == "gideon-proposals-waiting"
                )
                if not no_gpu:
                    nightly_index = next(
                        index for index, item in enumerate(rows["rules"])
                        if item["uid"] == "gideon-nightly-run-failed"
                    )
                    self.assertLess(rows["rules"].index(rule), nightly_index)
                self.assertEqual(rule["title"], "Proposals waiting")
                self.assertEqual(rule["condition"], "C")
                self.assertEqual(rule["for"], "0s")
                self.assertEqual(rule["noDataState"], "OK")
                self.assertEqual(rule["execErrState"], "OK")
                self.assertEqual(rule["labels"], {"class": "dashboard", "nudge": "true"})
                self.assertNotEqual(rule["labels"]["class"], "page")
                self.assertEqual(rule["annotations"], {
                    "summary": "Proposals are waiting for review",
                    "runbook": "docs/runbooks/observability.md §10",
                })
                self.assertNotIn("{{", json.dumps(rule["annotations"]))
                self.assertNotIn("$", json.dumps(rule["annotations"]))

                self.assertEqual(len(rule["data"]), 6)
                self.assertEqual([entry["refId"] for entry in rule["data"]], ["A", "B", "D", "E", "F", "C"])
                query, reduced, waiting_query, waiting_reduced, total, threshold = rule["data"]
                source = (
                    "FROM audit_log\n"
                    f"WHERE kind = '{tally.TALLY_KIND}'\n"
                    "  AND at <= $__timeTo()::timestamptz - interval '1 minute'\n"
                    "ORDER BY at DESC LIMIT 1\n"
                )
                for entry, ref, key, projection in (
                    (query, "A", "fired", "(detail->>'fired')::double precision"),
                    (waiting_query, "D", "waiting", "COALESCE((detail->>'waiting')::double precision, 0)"),
                ):
                    self.assertEqual(entry, {
                        "refId": ref, "relativeTimeRange": {"from": 60, "to": 0},
                        "datasourceUid": "gideon-rows", "model": {
                            "datasource": {"type": "postgres", "uid": "gideon-rows"},
                            "format": "table", "rawQuery": True,
                            "rawSql": f"SELECT {projection} AS value\n{source}", "refId": ref,
                        },
                    })
                    sql = entry["model"]["rawSql"]
                    self.assertEqual(re.findall(r"detail->>'([^']+)'", sql), [key])
                    self.assertIn(key, tally.DETAIL_KEYS)
                    self.assertEqual(re.findall(r"\b(?:FROM|JOIN)\s+(\w+)", sql, re.IGNORECASE), ["audit_log"])
                    self.assertEqual(re.findall(r"WHERE kind = '([^']+)'", sql), [tally.TALLY_KIND])
                    self.assertIn("ORDER BY at DESC LIMIT 1", sql)
                    self.assertIn("$__timeTo()", sql)
                    self.assertNotRegex(sql.lower(), r"\bnow\(\)|current_timestamp|clock_timestamp|statement_timestamp")
                self.assertEqual(query["model"]["rawSql"].split("\n", 1)[1], waiting_query["model"]["rawSql"].split("\n", 1)[1])
                self.assertEqual(query["relativeTimeRange"], waiting_query["relativeTimeRange"])
                for entry, ref, expression in ((reduced, "B", "A"), (waiting_reduced, "E", "D")):
                    self.assertEqual(entry, {
                        "refId": ref, "relativeTimeRange": {"from": 0, "to": 0},
                        "datasourceUid": "__expr__", "model": {
                            "datasource": {"type": "__expr__", "uid": "__expr__"},
                            "expression": expression, "reducer": "last", "refId": ref, "type": "reduce",
                        },
                    })
                self.assertEqual(total, {
                    "refId": "F", "relativeTimeRange": {"from": 0, "to": 0},
                    "datasourceUid": "__expr__", "model": {
                        "datasource": {"type": "__expr__", "uid": "__expr__"},
                        "expression": "${B} + ${E}", "refId": "F", "type": "math",
                    },
                })
                self.assertEqual(threshold["refId"], "C")
                self.assertEqual(threshold["model"]["type"], "threshold")
                self.assertEqual(threshold["model"]["expression"], "F")
                self.assertEqual(
                    threshold["model"]["conditions"], [{
                        "evaluator": {"params": [0], "type": "gt"}, "operator": {"type": "and"},
                        "query": {"params": ["F", "5m", "now"]}, "reducer": {"params": [], "type": "avg"}, "type": "query",
                    }],
                )

    def test_upstream_rule_uses_the_record_open_and_first_sighting_sql(self) -> None:
        def normalized(sql: str) -> str:
            return " ".join(sql.split())

        # Copy only the record's two CTEs, its open predicate, and its joins.
        state_ctes = record.WATCH_STATE_SQL.split("\nSELECT\n", 1)[0]
        state_joins = "FROM newest AS n\n" + record.WATCH_STATE_SQL.split(
            "\nFROM newest AS n\n", 1
        )[1]
        open_predicate = "a.latest_label IS NOT NULL\n" + record.WATCH_STATE_SQL.split(
            "    a.latest_label IS NOT NULL\n", 1
        )[1].split(" AS open,", 1)[0]
        for site_path in (EXAMPLE, SECOND):
            with self.subTest(site=site_path.name):
                document = yaml.safe_load(GrafanaRulesArtifact().emit(inputs(site_path, build_box=True)))
                self.assertNotIn("deleteRules", document)
                rows = next(group for group in document["groups"] if group["name"] == "rows")
                rules = rows["rules"]
                index = next(
                    position for position, item in enumerate(rules)
                    if item["uid"] == "gideon-proposals-waiting"
                )
                rule = rules[index + 1]
                self.assertEqual(rule["uid"], UPSTREAM_RULE_UID)
                self.assertEqual(rule["condition"], "C")
                self.assertEqual(rule["for"], "0s")
                self.assertEqual(rule["noDataState"], "OK")
                # A read error that resolved the notice would clear Alertmanager's
                # record of the sent email, so recovery would send it again.
                self.assertEqual(rule["execErrState"], "KeepLast")
                self.assertEqual(rule["labels"], {"class": "page", "upstream": "true"})
                self.assertEqual(
                    rule["annotations"],
                    {
                        "summary": "A new upstream snapshot for {{ $labels.source }} is unpinned",
                        "runbook": "docs/runbooks/observability.md §4",
                    },
                )
                query, reduce, threshold = rule["data"]
                self.assertEqual(query["datasourceUid"], "gideon-rows")
                self.assertEqual(query["model"]["datasource"], {
                    "type": "postgres", "uid": "gideon-rows",
                })
                self.assertEqual(query["model"]["format"], "table")
                sql = query["model"]["rawSql"]
                self.assertIn(normalized(state_ctes), normalized(sql))
                self.assertIn(normalized(state_joins), normalized(sql))
                self.assertIn(normalized(open_predicate), normalized(sql))
                self.assertIn(f"interval '{UPSTREAM_NOTICE_DAYS} days'", sql)
                self.assertIn("SELECT n.source AS source", sql)
                self.assertIn("THEN 1 ELSE 0 END AS value", sql)
                self.assertNotIn("source_snapshots", sql)
                self.assertEqual(reduce["model"]["expression"], "A")
                self.assertEqual(reduce["model"]["reducer"], "last")
                self.assertEqual(threshold["model"]["conditions"][0]["evaluator"], {
                    "params": [0], "type": "gt",
                })

    def test_receiving_offices_delete_the_build_box_upstream_rule(self) -> None:
        artifact = GrafanaRulesArtifact()
        build_box = yaml.safe_load(artifact.emit(inputs(EXAMPLE, build_box=True)))
        upstream_uid = next(
            rule["uid"] for group in build_box["groups"] for rule in group["rules"]
            if rule["title"] == "Upstream watch notice"
        )
        for site_path, no_gpu in ((EXAMPLE, False), (SECOND, False), (EXAMPLE, True)):
            with self.subTest(site=site_path.name, no_gpu=no_gpu):
                document = yaml.safe_load(artifact.emit(inputs(site_path, no_gpu=no_gpu)))
                uids = {rule["uid"] for group in document["groups"] for rule in group["rules"]}
                self.assertNotIn(upstream_uid, uids)
                self.assertEqual(document["deleteRules"], [{"orgId": 1, "uid": upstream_uid}])

    def test_notification_log_covers_repeats_that_outlast_alert_windows(self) -> None:
        def seconds(duration: str) -> float:
            match = re.fullmatch(r"([0-9]+)(ms|s|m|h|d)", duration)
            self.assertIsNotNone(match)
            assert match is not None
            return int(match.group(1)) * {
                "ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400,
            }[match.group(2)]

        for receiver, repeat, window_days in (
            ("upstream", UPSTREAM_REPEAT, UPSTREAM_NOTICE_DAYS),
            ("incident", INCIDENT_REPEAT, INCIDENT_WINDOW_DAYS),
        ):
            with self.subTest(receiver=receiver):
                self.assertGreaterEqual(seconds(NOTIFICATION_LOG_RETENTION), seconds(repeat))
                self.assertGreater(seconds(repeat), window_days * 86400)

    def test_turn_rules_grade_the_prometheus_queries_as_pages(self) -> None:
        groups = yaml.safe_load(GrafanaRulesArtifact().emit(inputs()))["groups"]
        rules = {rule["uid"]: rule for group in groups if group["name"] == "metrics" for rule in group["rules"]}
        for uid, pending, window, operator, threshold in (
            ("gideon-rerank-timeouts", "0s", RERANK_TIMEOUTS_WINDOW_MINUTES, "gt", 0),
            ("gideon-turn-slo-breach", TURN_SLO_PENDING_PERIOD, TURN_SLO_WINDOW_MINUTES, "lt", TURN_SLO_SHARE),
            ("gideon-search-unavailable", "0s", SEARCH_UNAVAILABLE_WINDOW_MINUTES, "gt", 0),
            ("gideon-audit-row-unconfirmed", "0s", AUDIT_UNCONFIRMED_WINDOW_MINUTES, "gt", 0),
        ):
            with self.subTest(rule=uid):
                rule = rules[uid]
                self.assertEqual(rule["for"], pending)
                self.assertEqual(rule["noDataState"], "OK")
                self.assertEqual(rule["execErrState"], "OK")
                self.assertEqual(rule["labels"], {"class": "page"})
                self.assertEqual(rule["annotations"]["runbook"], "docs/runbooks/observability.md §4")
                self.assertFalse(rule["isPaused"])
                query, condition = rule["data"]
                self.assertEqual(query["datasourceUid"], "prometheus")
                self.assertTrue(query["model"]["instant"])
                self.assertEqual(query["relativeTimeRange"], {"from": window * 60, "to": 0})
                self.assertEqual(condition["refId"], rule["condition"])
                self.assertEqual(condition["datasourceUid"], "__expr__")
                model = condition["model"]
                self.assertEqual(model["type"], "threshold")
                self.assertEqual(model["expression"], query["refId"])
                self.assertEqual(
                    [item["evaluator"] for item in model["conditions"]],
                    [{"params": [threshold], "type": operator}],
                )
        rerank_query = rules["gideon-rerank-timeouts"]["data"][0]["model"]["expr"]
        self.assertEqual(
            rerank_query,
            f'sum(increase({measures.RERANK_QUEUE_TIMEOUTS_METRIC}{{job="{API_METRICS_JOB_NAME}"}}'
            f'[{RERANK_TIMEOUTS_WINDOW_MINUTES}m]))',
        )
        self.assertIn("{{ $labels.measure }}", rules["gideon-turn-slo-breach"]["annotations"]["summary"])

    def test_search_unavailable_query_counts_failed_turns_from_all_sources(self) -> None:
        groups = yaml.safe_load(GrafanaRulesArtifact().emit(inputs()))["groups"]
        rule = next(rule for group in groups for rule in group["rules"] if rule["uid"] == "gideon-search-unavailable")
        self.assertEqual(rule["title"], "Legal search unavailable")
        self.assertEqual(rule["annotations"]["summary"], "A Legal turn found no servable generation")
        self.assertEqual(TURNS_METRIC, measures.TURNS_METRIC)
        self.assertEqual(TURN_FAILED_OUTCOME, "failed")
        self.assertIn(TURN_FAILED_OUTCOME, measures.OUTCOME_VOCABULARY)
        self.assertEqual(TURN_NO_LIVE_GENERATION_STATE, State.NO_LIVE_GENERATION.value)
        self.assertEqual(
            rule["data"][0]["model"]["expr"],
            f'sum(increase({TURNS_METRIC}{{job="{API_METRICS_JOB_NAME}",outcome="{TURN_FAILED_OUTCOME}",'
            f'state="{TURN_NO_LIVE_GENERATION_STATE}"}}[{SEARCH_UNAVAILABLE_WINDOW_MINUTES}m]))',
        )

    def test_unconfirmed_audit_rule_groups_counter_increases_by_kind(self) -> None:
        groups = yaml.safe_load(GrafanaRulesArtifact().emit(inputs()))["groups"]
        rule = next(rule for group in groups for rule in group["rules"] if rule["uid"] == "gideon-audit-row-unconfirmed")
        self.assertEqual(rule["title"], "Audit row unconfirmed")
        self.assertEqual(rule["annotations"]["summary"], "An audit row of kind {{ $labels.kind }} was not confirmed kept")
        self.assertEqual(AUDIT_ROWS_UNCONFIRMED_METRIC, measures.AUDIT_ROWS_UNCONFIRMED_METRIC)
        self.assertEqual(
            rule["data"][0]["model"]["expr"],
            f'sum by (kind) (increase({AUDIT_ROWS_UNCONFIRMED_METRIC}{{job="{API_METRICS_JOB_NAME}"}}'
            f'[{AUDIT_UNCONFIRMED_WINDOW_MINUTES}m]))',
        )

    def test_turn_slo_query_uses_exact_user_buckets_and_guards_empty_windows(self) -> None:
        groups = yaml.safe_load(GrafanaRulesArtifact().emit(inputs()))["groups"]
        rule = next(rule for group in groups for rule in group["rules"] if rule["uid"] == "gideon-turn-slo-breach")
        branches = re.split(r' or (?=\(label_replace\()', rule["data"][0]["model"]["expr"])
        shares_by_measure = {}
        for branch in branches:
            wrapper = re.fullmatch(r'\(label_replace\((.+), "measure", "(M\d+)", "", ""\)\)', branch)
            assert wrapper is not None, branch
            branch_share, name = wrapper.groups()
            shares_by_measure[name] = branch_share

        histograms = {
            "M1": (measures.RETRIEVAL_METRIC, measures.RETRIEVAL_BUCKETS),
            "M2": (measures.THROUGH_RERANK_METRIC, measures.THROUGH_RERANK_BUCKETS),
            "M4": (measures.FIRST_PARAGRAPH_METRIC, measures.ANSWER_BUCKETS),
            "M5": (measures.COMPLETE_METRIC, measures.ANSWER_BUCKETS),
        }
        self.assertCountEqual([entry.name for entry in TURN_SLO_MEASURES], histograms)
        self.assertEqual(len(branches), len(histograms))
        self.assertCountEqual(shares_by_measure, histograms)
        for entry in TURN_SLO_MEASURES:
            with self.subTest(measure=entry.name):
                share = turn_slo_share_expression(entry)
                expected = turn_slo_build_mark(share) if entry.name == "M1" else share
                self.assertEqual(shares_by_measure[entry.name], expected)
                # The guard must use the same ungrouped count as the division.
                expression = re.fullmatch(
                    r'\(sum\(increase\((?P<series>\w+)_bucket'
                    r'\{job="(?P<job>[^"]+)",source="(?P<source>[^"]+)",le="(?P<edge>[^"]+)"\}'
                    r'\[(?P<window>\d+)m\]\)\) / '
                    r'(?P<count>sum\(increase\((?P=series)_count'
                    r'\{job="(?P=job)",source="(?P=source)"\}\[(?P=window)m\]\)\))\)'
                    r' and (?P=count) > 0',
                    share,
                )
                assert expression is not None, share
                series, edges = histograms[entry.name]
                self.assertEqual(expression["series"], series)
                self.assertEqual(expression["job"], API_METRICS_JOB_NAME)
                self.assertEqual(expression["source"], "user")
                self.assertIn(expression["source"], measures.SOURCE_VOCABULARY)
                self.assertIn(expression["edge"], {str(edge) for edge in edges})
                self.assertEqual(float(expression["edge"]), entry.bound_seconds)
                self.assertEqual(int(expression["window"]), TURN_SLO_WINDOW_MINUTES)
                self.assertLess(int(expression["window"]), int(rule["for"].removesuffix("m")))

    def test_turn_slo_build_mark_uses_the_worker_series_and_preserves_the_plain_share(self) -> None:
        self.assertEqual(WORKER_QUEUE_JOBS_METRIC, metrics.QUEUE_JOBS_METRIC)
        self.assertIn(WORKER_DOING_STATUS, metrics.LIVE_STATUSES)
        self.assertEqual(DENSE_QUEUE, LEXICAL_QUEUE)
        self.assertIn(DENSE_QUEUE, metrics.KNOWN_QUEUES)

        share = "fictitious_share and fictitious_count > 0"
        self.assertEqual(
            turn_slo_build_mark(share),
            f"((({share}) < {TURN_SLO_SHARE}) - on() "
            f'(max(max_over_time({metrics.QUEUE_JOBS_METRIC}{{job="{WORKER_JOB_NAME}",'
            f'queue="{LEXICAL_QUEUE}",status="{WORKER_DOING_STATUS}"}}'
            f"[{TURN_SLO_WINDOW_MINUTES}m])) > bool 0)) or ({share})",
        )
        # The bool comparison subtracts 1 for a build, making a share below the line negative.
        self.assertLessEqual(TURN_SLO_SHARE, 1)

    def test_turn_slo_summary_names_the_build_only_below_zero(self) -> None:
        groups = yaml.safe_load(GrafanaRulesArtifact().emit(inputs()))["groups"]
        rule = next(rule for group in groups for rule in group["rules"] if rule["uid"] == "gideon-turn-slo-breach")
        plain_summary = "Research turn latency exceeded the {{ $labels.measure }} objective"
        self.assertEqual(
            rule["annotations"]["summary"],
            "{{ if lt $values.A.Value 0.0 }}" + plain_summary + " while an index job was running"
            + "{{ else }}" + plain_summary + "{{ end }}",
        )

    def test_turn_slo_bounds_match_appendix_b(self) -> None:
        self.assertEqual(
            {entry.name: entry.bound_seconds for entry in TURN_SLO_MEASURES},
            {"M1": 1, "M2": 6, "M4": 120, "M5": 300},
        )

    @unittest.skipIf(absent_from_export(SPEC, ROOT), "The build spec is omitted from the public export.")
    def test_turn_slo_measures_match_appendix_b_rows(self) -> None:
        _, _, appendix = (ROOT / SPEC).read_text(encoding="utf-8").partition("\n## Appendix B ")
        register = appendix.split("\n## ", 1)[0]
        rows = dict(re.findall(r"^\| (M[1245]) \| ([^|\n]+) \|", register, re.MULTILINE))
        for entry in TURN_SLO_MEASURES:
            with self.subTest(measure=entry.name):
                row = rows[entry.name]
                bound = re.search(r"≤ ([\d.]+) s\b", row)
                assert bound is not None, row
                self.assertEqual(float(bound.group(1)), entry.bound_seconds)
                if entry.name in ("M4", "M5"):
                    self.assertRegex(row, r"at 25 sessions\b")

    def test_nightly_rules_cover_each_suite_and_only_gpu_hosts(self) -> None:
        nightly_uids = {
            "gideon-nightly-run-failed",
            "gideon-nightly-run-aborted",
            "gideon-nightly-run-overdue",
        }
        generation_suites = {suite for suite in NIGHTLY_SUITES if CallSurface.STORES in SLICE_RUNNERS[suite].surfaces}
        self.assertEqual(NIGHTLY_GENERATION_SUITES, generation_suites)
        suite_marks = [(suite, suite in generation_suites) for suite in NIGHTLY_SUITES]
        self.assertEqual(suite_marks[2], ("pipe-last-mile", True))
        self.assertEqual(suite_marks[4], ("planted-instructions", False))
        collection = generations.COLLECTIONS[0].name
        self.assertEqual(NIGHTLY_LIVE_STATE, "live")
        self.assertIn(NIGHTLY_LIVE_STATE, GENERATION_STATES)
        uids_by_host: dict[bool, set[str]] = {}
        for no_gpu in (False, True):
            with self.subTest(no_gpu=no_gpu):
                groups = yaml.safe_load(GrafanaRulesArtifact().emit(inputs(no_gpu=no_gpu)))[
                    "groups"
                ]
                uids_by_host[no_gpu] = {
                    rule["uid"] for group in groups for rule in group["rules"]
                }
                nightly = {
                    rule["uid"]: rule
                    for group in groups
                    for rule in group["rules"]
                    if rule["uid"] in nightly_uids
                }
                self.assertEqual(set(nightly), set() if no_gpu else nightly_uids)
                if no_gpu:
                    continue
                rows = next(group for group in groups if group["name"] == "rows")
                for uid, rule in nightly.items():
                    self.assertIn(rule, rows["rules"])
                    self.assertEqual(rule["condition"], "C")
                    self.assertEqual(rule["for"], "0s")
                    self.assertEqual(rule["labels"], {"class": "page"})
                    self.assertEqual(rule["annotations"]["runbook"], "docs/runbooks/observability.md §4")
                    self.assertEqual(rule["annotations"]["summary"].count("$"), 1)
                    self.assertIn("{{ $labels.slice }}", rule["annotations"]["summary"])
                    query = rule["data"][0]
                    self.assertEqual(query["datasourceUid"], "gideon-rows")
                    self.assertEqual(query["model"]["datasource"]["uid"], "gideon-rows")
                    self.assertEqual(query["model"]["format"], "table")
                    sql = query["model"]["rawSql"]
                    self.assertEqual(
                        [(suite, mark == "true") for suite, mark in re.findall(r"\('([^']+)', (true|false)\)", sql)],
                        suite_marks,
                    )
                    self.assertIn("SELECT suites.slice AS slice,", sql)
                    self.assertIn("AS value", sql)
                    self.assertIn("WITH suites(slice, requires_generation) AS (VALUES ", sql)
                    self.assertIn(
                        "live_generation AS ( SELECT EXISTS ( SELECT 1 FROM index_generations "
                        f"WHERE collection = '{collection}' AND state = '{NIGHTLY_LIVE_STATE}' ) AS present )",
                        " ".join(sql.split()),
                    )
                    self.assertEqual(sql.count("FROM index_generations"), 1)
                    self.assertEqual(sql.count(f"'{NIGHTLY_LIVE_STATE}'"), 1)
                    self.assertIn("CASE WHEN suites.requires_generation AND NOT live_generation.present THEN 0", sql)
                    self.assertIn("FROM suites\nCROSS JOIN live_generation\n", sql)
                    self.assertIn("LEFT JOIN LATERAL", sql)
                    self.assertIn("FROM eval_runs", sql)
                    self.assertIn("kind = 'nightly'", sql)
                    self.assertIn("stack = 'production'", sql)
                    self.assertIn("slice = suites.slice", sql)
                    self.assertIn("ORDER BY started_at DESC LIMIT 1", sql)
                    self.assertEqual(rule["data"][1]["model"]["expression"], "A")
                    threshold = rule["data"][2]["model"]["conditions"][0]["evaluator"]
                    self.assertEqual(threshold["type"], "gt")
                    if uid == "gideon-nightly-run-overdue":
                        self.assertEqual(threshold["params"], [NIGHTLY_OVERDUE_SECONDS])
                        self.assertIn(
                            "ELSE COALESCE(EXTRACT(EPOCH FROM (now() - latest.started_at)), "
                            f"{NIGHTLY_OVERDUE_SECONDS + 1})\n",
                            sql,
                        )
                        self.assertEqual(rule["noDataState"], "Alerting")
                        self.assertEqual(rule["execErrState"], "Alerting")
                    else:
                        self.assertEqual(threshold["params"], [0])
                        self.assertIn("ELSE 0 END AS value", sql)
                        self.assertEqual(rule["noDataState"], "OK")
                        self.assertEqual(rule["execErrState"], "OK")
                self.assertIn(
                    "WHEN latest.verdict = 'fail' AND NOT latest.partial THEN 1 ELSE 0",
                    nightly["gideon-nightly-run-failed"]["data"][0]["model"]["rawSql"],
                )
                self.assertIn(
                    "WHEN latest.partial THEN 1 ELSE 0",
                    nightly["gideon-nightly-run-aborted"]["data"][0]["model"]["rawSql"],
                )
        gpu_only_rules = nightly_uids | {
            "gideon-conflicts-wall-incident",
            "gideon-engine-down",
            "gideon-driver-drift",
            "gideon-memory-under-profile",
            "gideon-gpu-count-under-profile",
            "gideon-api-probe-failing",
            "gideon-rerank-timeouts",
            "gideon-turn-slo-breach",
            "gideon-search-unavailable",
            "gideon-audit-row-unconfirmed",
        }
        self.assertEqual(uids_by_host[True], uids_by_host[False] - gpu_only_rules)

    def test_data_volume_rule_combines_percent_and_measured_reserve_as_one_condition(self) -> None:
        for site_path, no_gpu in ((EXAMPLE, False), (SECOND, False), (EXAMPLE, True)):
            with self.subTest(site=site_path.name, no_gpu=no_gpu):
                document = yaml.safe_load(GrafanaRulesArtifact().emit(inputs(site_path, no_gpu=no_gpu)))
                rules = {rule["uid"]: rule for group in document["groups"] for rule in group["rules"]}
                rule = rules["gideon-data-volume-low"]
                self.assertEqual(rule["condition"], "E")
                self.assertEqual(rule["for"], "0s")
                self.assertEqual(rule["noDataState"], "OK")
                self.assertEqual(rule["execErrState"], "OK")
                self.assertEqual(rule["labels"], {"class": "page"})
                self.assertFalse(rule["isPaused"])
                self.assertEqual(rule["annotations"]["runbook"], "docs/runbooks/observability.md §4")
                self.assertEqual(rule["annotations"]["summary"],
                    f"The data volume has less than {FILESYSTEM_LOW_PERCENT} percent free or less than "
                    f"{ALERT_RESERVE_MULTIPLIER} times the promoted generations' bytes free")
                data = {item["refId"]: item for item in rule["data"]}
                self.assertEqual(list(data), ["A", "B", "C", "A_reduced", "B_reduced", "C_reduced", "D", "E"])
                self.assertEqual(rule["data"][0], data["A"])
                self.assertEqual(data["A"], {
                    "refId": "A", "relativeTimeRange": {"from": 60, "to": 0},
                    "datasourceUid": "prometheus", "model": {
                        "datasource": {"type": "prometheus", "uid": "prometheus"},
                        "expr": '100 * node_filesystem_avail_bytes{mountpoint="/data"} / node_filesystem_size_bytes{mountpoint="/data"}',
                        "instant": True, "intervalMs": 1000, "maxDataPoints": 43200, "refId": "A",
                    },
                })
                self.assertEqual(data["B"]["datasourceUid"], data["A"]["datasourceUid"])
                self.assertEqual(data["B"]["relativeTimeRange"], data["A"]["relativeTimeRange"])
                self.assertEqual(data["B"]["model"], {
                    **data["A"]["model"], "expr": 'node_filesystem_avail_bytes{mountpoint="/data"}', "refId": "B",
                })
                backup = rules["gideon-backup-set-overdue"]["data"][0]
                self.assertEqual(data["C"]["datasourceUid"], backup["datasourceUid"])
                self.assertEqual(data["C"]["relativeTimeRange"], backup["relativeTimeRange"])
                for key in ("datasource", "format", "rawQuery"):
                    self.assertEqual(data["C"]["model"][key], backup["model"][key])
                self.assertEqual(data["C"]["model"]["refId"], "C")
                self.assertEqual(" ".join(data["C"]["model"]["rawSql"].split()),
                    "SELECT COALESCE(sum(bytes), 0) AS value FROM public.index_generations WHERE state = 'live'")
                for query, reducer, seconds in (("A", "mean", 300), ("B", "last", 0), ("C", "last", 0)):
                    reduced = data[f"{query}_reduced"]
                    self.assertEqual(reduced["relativeTimeRange"], {"from": seconds, "to": 0})
                    self.assertEqual(reduced["datasourceUid"], "__expr__")
                    self.assertEqual(reduced["model"], {
                        "datasource": {"type": "__expr__", "uid": "__expr__"},
                        "expression": query, "reducer": reducer, "refId": f"{query}_reduced", "type": "reduce",
                    })
                self.assertEqual(data["D"]["datasourceUid"], "__expr__")
                self.assertEqual(data["D"]["model"], {
                    "datasource": {"type": "__expr__", "uid": "__expr__"}, "refId": "D", "type": "math",
                    "expression": (
                        f"(${{A_reduced}} < {FILESYSTEM_LOW_PERCENT}) || "
                        f"(${{B_reduced}} < {ALERT_RESERVE_MULTIPLIER} * ${{C_reduced}})"
                    ),
                })
                self.assertEqual(data_volume_percent(rule), FILESYSTEM_LOW_PERCENT)
                threshold = data["E"]
                self.assertEqual(threshold["datasourceUid"], "__expr__")
                self.assertEqual(threshold["model"]["type"], "threshold")
                self.assertEqual(threshold["model"]["expression"], "D")
                self.assertEqual(threshold["model"]["conditions"], [{
                    "evaluator": {"params": [0], "type": "gt"}, "operator": {"type": "and"},
                    "query": {"params": ["D", "5m", "now"]}, "reducer": {"params": [], "type": "avg"}, "type": "query",
                }])

    def test_host_filesystem_rule_covers_both_mountpoints_and_reuses_data_threshold(self) -> None:
        """Each rendered host filesystem page follows its exact contract."""

        for site_path, no_gpu in ((EXAMPLE, False), (SECOND, False), (EXAMPLE, True)):
            with self.subTest(site=site_path.name, no_gpu=no_gpu):
                site_inputs = inputs(site_path, no_gpu=no_gpu)
                document = yaml.safe_load(GrafanaRulesArtifact().emit(site_inputs))
                groups = document["groups"]
                rule = next(
                    rule
                    for group in groups
                    for rule in group["rules"]
                    if rule["uid"] == "gideon-host-filesystem-low"
                )
                metrics_group = next(group for group in groups if group["name"] == "metrics")
                self.assertIn(rule, metrics_group["rules"])
                self.assertEqual(rule["condition"], "B")
                self.assertEqual(rule["for"], "0s")
                query = next(item for item in rule["data"] if item["refId"] == "A")
                self.assertTrue(query["model"]["instant"])
                expression = re.fullmatch(
                    r'100 \* node_filesystem_avail_bytes\{mountpoint=~"([^"]+)"\}'
                    r' / node_filesystem_size_bytes\{mountpoint=~"([^"]+)"\}',
                    query["model"]["expr"],
                )
                self.assertIsNotNone(expression)
                assert expression is not None
                expected_mountpoints = {"/", "/var/lib/docker"}
                for matcher in expression.groups():
                    mountpoints = matcher.split("|")
                    self.assertEqual(len(mountpoints), len(expected_mountpoints))
                    self.assertEqual(set(mountpoints), expected_mountpoints)

                data_rule = next(
                    rule
                    for group in groups
                    for rule in group["rules"]
                    if rule["uid"] == "gideon-data-volume-low"
                )
                data_threshold = data_volume_percent(data_rule)
                filesystem_evaluator = next(
                    item
                    for item in rule["data"]
                    if item["refId"] == rule["condition"]
                )["model"]["conditions"][0]["evaluator"]
                self.assertEqual(filesystem_evaluator["type"], "lt")
                self.assertEqual(filesystem_evaluator["params"], [data_threshold])
                self.assertEqual(
                    rule["annotations"]["summary"],
                    "The filesystem {{ $labels.mountpoint }} has less than 15 percent free",
                )
                self.assertEqual(rule["annotations"]["runbook"], "docs/runbooks/observability.md §4")
                self.assertEqual(rule["labels"]["class"], "page")

    def test_driver_drift_is_rendered_only_for_a_tested_fictitious_lock(self) -> None:
        lock_text = (ROOT / "host.lock").read_text(encoding="utf-8")
        fake_text = re.sub(
            r"(?m)^  tested:.*$", '  tested: "1000.0.0"', lock_text, count=1
        )
        fake_result = load_host_lock_text(fake_text)
        self.assertTrue(fake_result.ok, fake_result.errors)
        assert fake_result.lock is not None
        with_driver = yaml.safe_load(
            GrafanaRulesArtifact().emit(inputs(lock=fake_result.lock))
        )
        with_driver_rules = {
            rule["uid"]
            for group in with_driver["groups"]
            for rule in group["rules"]
        }
        self.assertIn("gideon-driver-drift", with_driver_rules)
        self.assertIn("gideon-engine-down", with_driver_rules)
        self.assertIn("1000.0.0", GrafanaRulesArtifact().emit(inputs(lock=fake_result.lock)))

        without_driver = yaml.safe_load(
            GrafanaRulesArtifact().emit(inputs(lock=load_host_lock_text(
                fake_text.replace('tested: "1000.0.0"', "tested: null")
            ).lock))
        )
        without_driver_rules = {
            rule["uid"]
            for group in without_driver["groups"]
            for rule in group["rules"]
        }
        self.assertNotIn("gideon-driver-drift", without_driver_rules)
        self.assertIn("gideon-engine-down", without_driver_rules)

        no_gpu_rules = yaml.safe_load(
            GrafanaRulesArtifact().emit(inputs(lock=fake_result.lock, no_gpu=True))
        )
        no_gpu_rule_uids = {
            rule["uid"]
            for group in no_gpu_rules["groups"]
            for rule in group["rules"]
        }
        self.assertNotIn("gideon-driver-drift", no_gpu_rule_uids)
        self.assertNotIn("gideon-engine-down", no_gpu_rule_uids)
        no_gpu_target_down = next(
            rule
            for group in no_gpu_rules["groups"]
            for rule in group["rules"]
            if rule["uid"] == "gideon-target-down"
        )
        self.assertIn(
            f'up{{job!="{ENGINE_JOB_NAME}"}}',
            no_gpu_target_down["data"][0]["model"]["expr"],
        )

    def test_profile_floor_rules_follow_the_selected_models_lock(self) -> None:
        lock_text = (ROOT / "models.lock").read_text(encoding="utf-8")
        # Fictitious floors, deliberately different from the committed lock.
        fake_text = re.sub(r"(?m)^      dram_gb:.*$", "      dram_gb: 10000", lock_text)
        fake_text = re.sub(r"(?m)^        count:.*$", "        count: 1000", fake_text)
        loaded = load_models_lock(ROOT / "models.lock")
        fictitious = load_models_lock_text(fake_text)
        floor_uids = {"gideon-memory-under-profile", "gideon-gpu-count-under-profile"}
        for result in (loaded, fictitious):
            self.assertTrue(result.ok, result.errors)
            assert result.lock is not None
            for site_path, build_box in ((EXAMPLE, False), (SECOND, False), (EXAMPLE, True)):
                base = inputs(site_path, build_box=build_box)
                profile = select_profile(result.lock, base.site.hardware_profile)
                assert isinstance(profile, HardwareProfile)
                requires = profile.requires
                if result is fictitious:
                    self.assertNotEqual(requires.dram_gb, base.profile.requires.dram_gb)
                    self.assertNotEqual(requires.gpu.count, base.profile.requires.gpu.count)
                for no_gpu in (False, True):
                    with self.subTest(
                        site=site_path.name, build_box=build_box,
                        fictitious=result is fictitious, no_gpu=no_gpu,
                    ):
                        # Floors also render when there is no tested driver.
                        site_inputs = replace(
                            base, profile=profile, no_gpu=no_gpu,
                            lock=replace(base.lock, driver=replace(base.lock.driver, tested=None)),
                        )
                        groups = yaml.safe_load(GrafanaRulesArtifact().emit(site_inputs))["groups"]
                        rules = {rule["uid"]: rule for group in groups for rule in group["rules"]}
                        self.assertNotIn("gideon-driver-drift", rules)
                        self.assertEqual(set(rules) & floor_uids, set() if no_gpu else floor_uids)
                        if no_gpu:
                            continue
                        jobs = yaml.safe_load(PrometheusConfigArtifact().emit(site_inputs))["scrape_configs"]
                        dcgm = next(
                            job for job in jobs
                            if job.get("static_configs") == [{"targets": ["dcgm-exporter:9400"]}]
                        )
                        self.assertEqual(dcgm["job_name"], DCGM_JOB_NAME)
                        metrics = next(group for group in groups if group["name"] == "metrics")
                        self.assertEqual(metrics["interval"], "1m")
                        for uid, title, expression, floor, summary in (
                            (
                                "gideon-memory-under-profile", "Memory under profile",
                                "node_memory_MemTotal_bytes / 1e9", requires.dram_gb,
                                'The host has {{ printf "%.1f" $values.A.Value }} GB, '
                                f"the profile requires {requires.dram_gb} GB",
                            ),
                            (
                                "gideon-gpu-count-under-profile", "GPU count under profile",
                                '(count(DCGM_FI_DEV_GPU_UTIL_RATIO) or vector(0)) '
                                f'and on() (up{{job="{DCGM_JOB_NAME}"}} == 1)', requires.gpu.count,
                                "The host has {{ $values.A.Value }} GPU(s), "
                                f"the profile requires {requires.gpu.count}",
                            ),
                        ):
                            with self.subTest(uid=uid):
                                rule = rules[uid]
                                self.assertIn(rule, metrics["rules"])
                                self.assertEqual(rule["title"], title)
                                self.assertEqual(rule["condition"], "B")
                                self.assertEqual(rule["for"], "0s")
                                self.assertEqual(rule["noDataState"], "OK")
                                self.assertEqual(rule["execErrState"], "OK")
                                self.assertFalse(rule["isPaused"])
                                self.assertEqual(rule["labels"], {"class": "page"})
                                self.assertEqual(rule["annotations"], {
                                    "summary": summary,
                                    "runbook": "docs/runbooks/observability.md §4",
                                })
                                query, threshold = rule["data"]
                                self.assertEqual(query["refId"], "A")
                                self.assertEqual(query["relativeTimeRange"], {"from": 60, "to": 0})
                                self.assertEqual(query["datasourceUid"], "prometheus")
                                self.assertEqual(query["model"], {
                                    "datasource": {"type": "prometheus", "uid": "prometheus"},
                                    "expr": expression, "instant": True,
                                    "intervalMs": 1000, "maxDataPoints": 43200, "refId": "A",
                                })
                                self.assertEqual(threshold["refId"], "B")
                                self.assertEqual(threshold["datasourceUid"], "__expr__")
                                self.assertEqual(threshold["model"]["type"], "threshold")
                                self.assertEqual(threshold["model"]["expression"], "A")
                                self.assertEqual(threshold["model"]["conditions"][0]["evaluator"], {
                                    "type": "lt", "params": [floor],
                                })

    def test_alerting_templates_are_all_yaml_documents(self) -> None:
        for artifact in (
            GrafanaContactPointsArtifact(),
            GrafanaPoliciesArtifact(),
            GrafanaTimeIntervalsArtifact(),
            GrafanaRulesArtifact(),
        ):
            with self.subTest(path=artifact.relative_path):
                self.assertIsNotNone(yaml.safe_load(artifact.emit(inputs())))


class DrillIntervalTable(unittest.TestCase):
    def test_interval_seconds_cover_exactly_the_calendar_table(self) -> None:
        # The overdue rule's threshold and the drill timer read the same site
        # key; the two tables must accept the same values, derived here.
        from gideon.host.render.systemd import DRILL_CALENDAR

        self.assertEqual(set(DRILL_MAX_GAP_DAYS), set(DRILL_CALENDAR))


if __name__ == "__main__":
    unittest.main()
