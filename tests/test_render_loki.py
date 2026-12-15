"""Loki's private Compose service, retained journal copy, and metrics scrape.

The render inputs load the image pin from images.lock.
"""

import hashlib
import unittest
from dataclasses import replace
from datetime import date

import yaml  # type: ignore[import-untyped]
from test_render import FIXTURE_CASES, inputs

from gideon.host.images import parse_registry, reference
from gideon.host.journal import JOURNAL_RETENTION_DAYS
from gideon.host.render import render_all
from gideon.host.render.command import (
    AppliedManifest,
    compose_digests,
    recreate_judgment,
)
from gideon.host.render.compose import ComposeArtifact, service_names
from gideon.host.render.loki import LOKI_CONFIG_PATH, LOKI_DATA_MOUNT, LOKI_DATA_ROOT


class LokiRender(unittest.TestCase):
    def test_block_config_and_scrape_on_every_host_kind(self) -> None:
        for host_kind, site, no_gpu, build_box in FIXTURE_CASES:
            with self.subTest(host_kind=host_kind):
                rendered_inputs = inputs(site, no_gpu=no_gpu, build_box=build_box)
                rendered = render_all(rendered_inputs)
                block = yaml.safe_load(rendered.by_path["compose.yaml"].content)["services"]["loki"]
                target = parse_registry(rendered_inputs.site.registry)
                assert target is not None
                pin = next(pin for pin in rendered_inputs.images.images if pin.name == "loki")
                self.assertEqual(block["image"], reference(target, pin))
                self.assertEqual(block["restart"], "unless-stopped")
                for field in ("ports", "user", "secrets", "depends_on"):
                    self.assertNotIn(field, block)
                self.assertEqual(block["networks"], ["gideon"])
                self.assertEqual(block["volumes"], [
                    "/etc/gideon/rendered/loki/config.yaml:/etc/loki/local-config.yaml:ro",
                    f"{LOKI_DATA_ROOT}:{LOKI_DATA_MOUNT}",
                ])
                self.assertEqual(block["command"], [
                    "-config.file=/etc/loki/local-config.yaml", "-reporting.enabled=false",
                ])
                self.assertEqual(block["healthcheck"]["test"], ["CMD", "/usr/bin/loki", "-health"])
                self.assertEqual(block["environment"], {
                    "TZ": rendered_inputs.site.office.timezone,
                    "GOMEMLIMIT": str(block["mem_limit"] * 85 // 100),
                })

                config = rendered.by_path[LOKI_CONFIG_PATH]
                retention = f"{JOURNAL_RETENTION_DAYS}d"
                self.assertEqual(config.owners, ("loki",))
                self.assertEqual(yaml.safe_load(config.content), {
                    "auth_enabled": False,
                    "server": {"http_listen_port": 3100, "log_level": "error"},
                    "common": {
                        "instance_addr": "127.0.0.1",
                        "path_prefix": LOKI_DATA_MOUNT,
                        "replication_factor": 1,
                        "ring": {"kvstore": {"store": "inmemory"}},
                    },
                    "storage_config": {"filesystem": {"directory": f"{LOKI_DATA_MOUNT}/chunks"}},
                    "schema_config": {"configs": [{
                        "from": date(2020, 10, 24),
                        "store": "tsdb",
                        "object_store": "filesystem",
                        "schema": "v13",
                        "index": {"prefix": "index_", "period": "24h"},
                    }]},
                    "compactor": {"retention_enabled": True, "delete_request_store": "filesystem"},
                    "limits_config": {"retention_period": retention, "max_query_length": f"{retention}1h"},
                })

                prometheus = yaml.safe_load(rendered.by_path["prometheus/prometheus.yml"].content)
                jobs = [job for job in prometheus["scrape_configs"] if job["job_name"] == "loki"]
                self.assertEqual(jobs, [{
                    "job_name": "loki",
                    "static_configs": [{"targets": ["loki:3100"]}],
                }])

    def test_go_memory_limit_follows_a_changed_profile_row(self) -> None:
        base = inputs()
        profile = replace(base.profile, memory=tuple(
            replace(row, gb=row.gb + 1) if row.service == "loki" else row
            for row in base.profile.memory
        ))
        services = yaml.safe_load(ComposeArtifact().emit(replace(base, profile=profile)))["services"]
        block = services["loki"]
        self.assertEqual(block["environment"]["GOMEMLIMIT"], str(block["mem_limit"] * 85 // 100))

    def test_data_root_and_mount_identity(self) -> None:
        self.assertEqual(LOKI_DATA_ROOT, "/data/observability/loki")
        self.assertEqual(LOKI_DATA_MOUNT, "/loki")

    def test_changed_config_recreates_loki_alone(self) -> None:
        base = inputs()
        previous = compose_digests(base)
        applied = AppliedManifest(
            files={
                item.relative_path: {
                    "sha256": hashlib.sha256(item.content.encode()).hexdigest(),
                    "owners": list(item.owners),
                }
                for item in render_all(base).files
            },
            services=previous.services,
            top_level=previous.top_level,
            top_level_parts=previous.top_level_parts,
        )
        template = f"{LOKI_CONFIG_PATH}.tmpl"
        changed = replace(base, templates={
            **base.templates,
            template: base.templates[template] + "# Fictitious config change\n",
        })
        judgment = recreate_judgment(
            render_all(changed), applied, service_names(changed), compose_digests(changed),
        )
        self.assertEqual(judgment.services, ("loki",))
        self.assertEqual(judgment.files, ("loki",))
