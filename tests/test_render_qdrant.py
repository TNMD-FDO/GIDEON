"""Qdrant's rendered Compose block, secret wrapper, and swap ceiling."""

import base64
import hashlib
import hmac
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml  # type: ignore[import-untyped]
from test_render import EXAMPLE, SECOND, inputs

from gideon.host.images import parse_registry, reference
from gideon.host.render.compose import ComposeArtifact, service_blocks
from gideon.host.render.egress import INTERNAL_NETWORK_NAME
from gideon.host.render.owui import OWUI_COLLECTION_NAMES
from gideon.host.render.parse import parse_service_names
from gideon.host.render.prometheus import PrometheusConfigArtifact
from gideon.host.render.qdrant import (
    QDRANT_DATA_ROOT,
    QDRANT_JOB_NAME,
    QDRANT_METRICS_PORT,
    QDRANT_READ_ONLY_SECRET_NAME,
    QDRANT_SECRET_NAME,
    QDRANT_SERVICE_NAME,
    QDRANT_SNAPSHOTS_MOUNT,
    QDRANT_SNAPSHOTS_ROOT,
    QDRANT_SNAPSHOTS_TEMP_DIR,
    QDRANT_STORAGE_MOUNT,
    QDRANT_TEMP_PATH,
    qdrant_metrics_target,
    qdrant_read_token,
    qdrant_rest_url,
)
from gideon.host.render.services import MountedSecret, secret_wrapper
from gideon.host.render.services.qdrant import QdrantService


def assert_read_token(
    test: unittest.TestCase, token: str, main_key: str, collections: tuple[str, ...]
) -> None:
    header, payload, signature = token.split(".")
    for part in (header, payload, signature):
        test.assertRegex(part, r"^[A-Za-z0-9_-]+$")

    def decode(part: str) -> bytes:
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))

    test.assertEqual(decode(header), b'{"alg":"HS256","typ":"JWT"}')
    claim = {"access": [{"collection": name, "access": "r"} for name in collections]}
    test.assertEqual(json.loads(decode(payload)), claim)
    test.assertEqual(decode(payload), json.dumps(claim, separators=(",", ":")).encode("utf-8"))
    test.assertEqual(
        decode(signature),
        hmac.new(main_key.encode("utf-8"), f"{header}.{payload}".encode("ascii"), hashlib.sha256).digest(),
    )


class QdrantReadToken(unittest.TestCase):
    def test_token_is_deterministic_and_signs_the_whole_read_only_claim(self) -> None:
        main_key = "fixture-moon-key-☾"
        token = qdrant_read_token(main_key, OWUI_COLLECTION_NAMES)
        assert_read_token(self, token, main_key, OWUI_COLLECTION_NAMES)
        self.assertEqual(qdrant_read_token(main_key, OWUI_COLLECTION_NAMES), token)

    def test_refuses_empty_key_empty_collections_and_repeated_names(self) -> None:
        main_key = "fixture-moon-key"
        for key, names, message in (
            ("", OWUI_COLLECTION_NAMES, "main key is empty"),
            (main_key, (), "requires collection names"),
            (main_key, ("moon_library", "moon_library"), "repeated collection names"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message) as raised:
                qdrant_read_token(key, names)
            self.assertNotIn(main_key, str(raised.exception))


class QdrantRender(unittest.TestCase):
    def test_definition_joins_the_store_tier(self) -> None:
        self.assertTrue(QdrantService.store)

    def test_rest_address_has_http_scheme_and_store_port(self) -> None:
        self.assertEqual(qdrant_rest_url(), "http://qdrant:6333")

    def test_scrape_job_uses_the_keyless_metrics_listener_on_every_host(self) -> None:
        for rendered_inputs in (
            inputs(EXAMPLE),
            inputs(SECOND),
            inputs(EXAMPLE, no_gpu=True),
        ):
            with self.subTest(
                site=rendered_inputs.site.hostname, no_gpu=rendered_inputs.no_gpu
            ):
                document = yaml.safe_load(PrometheusConfigArtifact().emit(rendered_inputs))
                jobs = [
                    job
                    for job in document["scrape_configs"]
                    if job["job_name"] == QDRANT_JOB_NAME
                ]
                self.assertEqual(len(jobs), 1)
                self.assertEqual(
                    jobs[0]["static_configs"],
                    [{"targets": [qdrant_metrics_target()]}],
                )
                self.assertNotIn("authorization", jobs[0])
                self.assertNotIn("metrics_path", jobs[0])

    def test_block_on_each_host_uses_its_pin_key_and_data_root(self) -> None:
        for rendered_inputs in (
            inputs(EXAMPLE),
            inputs(SECOND),
            inputs(EXAMPLE, no_gpu=True),
        ):
            with self.subTest(
                site=rendered_inputs.site.hostname, no_gpu=rendered_inputs.no_gpu
            ):
                block = service_blocks(rendered_inputs)[QDRANT_SERVICE_NAME]
                assert isinstance(block, dict)
                pin = next(
                    pin
                    for pin in rendered_inputs.images.images
                    if pin.name == QDRANT_SERVICE_NAME
                )
                target = parse_registry(rendered_inputs.site.registry)
                assert target is not None
                self.assertEqual(block["image"], reference(target, pin))
                self.assertEqual(block["restart"], "unless-stopped")
                self.assertEqual(
                    block["environment"],
                    {
                        "QDRANT__TELEMETRY_DISABLED": "true",
                        "QDRANT__SERVICE__ENABLE_STATIC_CONTENT": "false",
                        "QDRANT__SERVICE__JWT_RBAC": "true",
                        "QDRANT__SERVICE__METRICS_PORT": str(QDRANT_METRICS_PORT),
                        "QDRANT__STORAGE__SNAPSHOTS_PATH": QDRANT_SNAPSHOTS_MOUNT,
                        "QDRANT__STORAGE__TEMP_PATH": QDRANT_TEMP_PATH,
                        "TZ": rendered_inputs.site.office.timezone,
                    },
                )
                self.assertNotIn(
                    rendered_inputs.secrets[QDRANT_SECRET_NAME],
                    str(block["environment"]),
                )
                entrypoint = block["entrypoint"]
                assert isinstance(entrypoint, list)
                self.assertEqual(entrypoint[:2], ["sh", "-c"])
                self.assertEqual(entrypoint[3], QDRANT_SERVICE_NAME)
                self.assertIn(f"/run/secrets/{QDRANT_SECRET_NAME}", entrypoint[2])
                self.assertIn("QDRANT__SERVICE__API_KEY=$(cat", entrypoint[2])
                self.assertIn(f"/run/secrets/{QDRANT_READ_ONLY_SECRET_NAME}", entrypoint[2])
                self.assertIn("QDRANT__SERVICE__READ_ONLY_API_KEY=$(cat", entrypoint[2])
                self.assertIn('exec ./qdrant "$@"', entrypoint[2])
                self.assertEqual(
                    block["volumes"],
                    [
                        f"{QDRANT_DATA_ROOT}:{QDRANT_STORAGE_MOUNT}",
                        f"{QDRANT_SNAPSHOTS_ROOT}:{QDRANT_SNAPSHOTS_MOUNT}",
                    ],
                )
                self.assertEqual(QDRANT_TEMP_PATH, QDRANT_SNAPSHOTS_MOUNT)
                self.assertEqual(QDRANT_SNAPSHOTS_TEMP_DIR, "tmp")
                self.assertEqual(block["secrets"], [QDRANT_SECRET_NAME, QDRANT_READ_ONLY_SECRET_NAME])
                self.assertEqual(block["networks"], ["gideon", INTERNAL_NETWORK_NAME])
                self.assertIn("healthcheck", block)
                for absent in ("ports", "user", "command", "depends_on", "group_add"):
                    with self.subTest(absent=absent):
                        self.assertNotIn(absent, block)

    def test_only_the_stores_and_the_parse_containers_have_a_swap_ceiling(self) -> None:
        for rendered_inputs in (
            inputs(EXAMPLE),
            inputs(SECOND),
            inputs(EXAMPLE, no_gpu=True),
        ):
            with self.subTest(
                site=rendered_inputs.site.hostname, no_gpu=rendered_inputs.no_gpu
            ):
                for name, block in service_blocks(rendered_inputs).items():
                    assert isinstance(block, dict)
                    if name in {QDRANT_SERVICE_NAME, "opensearch", *parse_service_names()}:
                        self.assertEqual(
                            block["memswap_limit"], block["mem_limit"] + 4096
                        )
                    else:
                        self.assertNotIn("memswap_limit", block)

    def test_compose_strings_have_no_undoubled_variable_prefix(self) -> None:
        for rendered_inputs in (
            inputs(EXAMPLE),
            inputs(SECOND),
            inputs(EXAMPLE, no_gpu=True),
        ):
            with self.subTest(
                site=rendered_inputs.site.hostname, no_gpu=rendered_inputs.no_gpu
            ):
                document = ComposeArtifact().emit(rendered_inputs)
                self.assertIsNone(re.search(r"(?<!\$)\$[A-Za-z_{]", document))


class QdrantWrapper(unittest.TestCase):
    def test_wrapper_exports_both_secrets_to_the_server(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            main = Path(directory) / "qdrant-key"
            read_only = Path(directory) / "qdrant-read-only-key"
            main.write_text("fixture-qdrant-key\n")
            read_only.write_text("fixture-read-only-key\n")
            result = subprocess.run(
                secret_wrapper(
                    (
                        MountedSecret(str(main), "QDRANT__SERVICE__API_KEY", "qdrant API key"),
                        MountedSecret(str(read_only), "QDRANT__SERVICE__READ_ONLY_API_KEY", "qdrant read-only API key"),
                    ),
                    sys.executable,
                    QDRANT_SERVICE_NAME,
                )
                + [
                    "-c",
                    "import os; raise SystemExit((os.environ.get('QDRANT__SERVICE__API_KEY'), os.environ.get('QDRANT__SERVICE__READ_ONLY_API_KEY')) != ('fixture-qdrant-key', 'fixture-read-only-key'))",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_wrapper_refuses_missing_and_empty_file_of_either_secret(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for refused_name, words in (
                ("main", "qdrant API key"),
                ("read-only", "qdrant read-only API key"),
            ):
                for condition in ("missing", "empty"):
                    refused = Path(directory) / f"{refused_name}-{condition}"
                    if condition == "empty":
                        refused.write_text("")
                    other = Path(directory) / f"other-{refused_name}"
                    other.write_text("fixture-other-key\n")
                    main = refused if refused_name == "main" else other
                    read_only = refused if refused_name == "read-only" else other
                    with self.subTest(secret=refused):
                        result = subprocess.run(
                            secret_wrapper(
                                (
                                    MountedSecret(str(main), "QDRANT__SERVICE__API_KEY", "qdrant API key"),
                                    MountedSecret(str(read_only), "QDRANT__SERVICE__READ_ONLY_API_KEY", "qdrant read-only API key"),
                                ),
                                sys.executable,
                                QDRANT_SERVICE_NAME,
                            )
                            + ["-c", "raise SystemExit(23)"],
                            check=False,
                            capture_output=True,
                            text=True,
                        )
                        self.assertEqual(result.returncode, 1)
                        self.assertEqual(len(result.stderr.splitlines()), 1)
                        self.assertIn(str(refused), result.stderr)
                        self.assertIn(words, result.stderr)

    def test_one_secret_line_matches_the_engine_entrypoint(self) -> None:
        secret = "/run/secrets/engine_api_key"
        self.assertEqual(
            secret_wrapper(
                (MountedSecret(secret, "VLLM_API_KEY", "engine API key"),),
                "vllm serve",
                "gideon-generator",
            ),
            [
                "sh",
                "-c",
                'set -eu; if [ ! -s /run/secrets/engine_api_key ]; then echo "engine API key file is missing or empty: /run/secrets/engine_api_key" >&2; exit 1; fi; VLLM_API_KEY=$(cat /run/secrets/engine_api_key); export VLLM_API_KEY; exec vllm serve "$@"',
                "gideon-generator",
            ],
        )
