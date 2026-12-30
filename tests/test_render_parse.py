"""Contracts for the isolated parse services and their container backstops."""

import runpy
import unittest
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

from test_host_steps import image_user_ids
from test_render import SECOND, inputs, trial_inputs

from gideon.host import weights
from gideon.host.images import parse_registry, reference
from gideon.host.models import GIGABYTE, MODELS_LOCK_FIX
from gideon.host.render import parse
from gideon.host.render.api import API_MOUNT_TARGET, API_WORKING_DIRECTORY
from gideon.host.render.compose import SWAP_CEILING_BYTES, service_blocks
from gideon.host.render.services import SERVICES, image_pin
from gideon.host.render.services.parse import ParseService
from gideon.parse import limits, settings
from tools.imagebuild.build import _PARSE_SMOKE_SCRIPT


class ParseBlock(unittest.TestCase):
    def test_missing_parse_model_refuses_render_by_name(self) -> None:
        base = inputs()
        for name in parse.PARSE_MODEL_NAMES:
            with self.subTest(model=name):
                remaining = tuple(pin for pin in base.unserved if pin.name != name)
                with self.assertRaises(ValueError) as error:
                    service_blocks(replace(base, unserved=remaining))
                message = str(error.exception)
                self.assertTrue(message.startswith("Cannot render Compose:"))
                self.assertIn("models.lock's unserved", message)
                self.assertIn(name, message)
                self.assertTrue(message.endswith(MODELS_LOCK_FIX))

    def test_ocr_snapshot_matches_build_inputs_and_smoke_directory(self) -> None:
        """The image build, smoke check and parse service agree on the OCR files and directory."""
        image = Path("images") / parse.PARSE_IMAGE_NAME
        read_pins = runpy.run_path(str(image / "fetch-models.py"))["read_pins"]
        _, models = read_pins(image / "model-files.txt")
        self.assertEqual(parse.OCR_MODEL_FILES, tuple(model.name for model in models))

        dockerfile = (image / "Dockerfile").read_text(encoding="utf-8").replace("\\\n", " ")
        command, = (step for step in dockerfile.split(";") if "/fetch-models.py " in step)
        directory = Path(command.split()[-1])
        self.assertEqual(directory, parse.OCR_MODEL_DIRECTORY)
        self.assertEqual(directory.name, parse.OCR_MODEL_VIEW_FOLDER)
        self.assertIn(repr(str(directory)), _PARSE_SMOKE_SCRIPT)

    def test_definition_and_block_on_each_host_kind(self) -> None:
        names = parse.parse_service_names()
        definitions = tuple(service for service in SERVICES if isinstance(service, ParseService))
        self.assertEqual(tuple(service.name for service in definitions), names)
        self.assertEqual(len(definitions), parse.PARSE_CONTAINER_COUNT)
        uid, gid = image_user_ids(parse.PARSE_IMAGE_NAME)
        self.assertEqual((parse.PARSE_UID, parse.PARSE_GID), (uid, gid))
        self.assertEqual((uid, gid), image_user_ids("gideon"))
        for rendered_inputs in (inputs(), inputs(SECOND), inputs(no_gpu=True), trial_inputs()):
            target = parse_registry(rendered_inputs.site.registry)
            assert target is not None
            blocks = service_blocks(rendered_inputs)
            pins = {pin.name: pin for pin in rendered_inputs.unserved}
            expected = tuple(
                settings.ModelSnapshot(
                    "--".join(pin.repo.split("/")),
                    str(weights.repository_dir(pin.repo) / "snapshots" / pin.revision),
                    tuple(file.path for file in pin.files),
                )
                for pin in (pins["docling-layout"], pins["docling-tables"])
            ) + (
                settings.ModelSnapshot(
                    parse.OCR_MODEL_VIEW_FOLDER, str(parse.OCR_MODEL_DIRECTORY), parse.OCR_MODEL_FILES,
                ),
            )
            for definition, spool in zip(definitions, parse.parse_spool_paths(), strict=True):
                name = definition.name
                with self.subTest(site=rendered_inputs.site.hostname, no_gpu=rendered_inputs.no_gpu,
                                  profile=rendered_inputs.profile.name, service=name):
                    self.assertTrue(definition.applies(rendered_inputs))
                    self.assertEqual(definition.sources, ("gideon/parse",))
                    self.assertFalse(definition.internal)
                    self.assertFalse(definition.swap)
                    self.assertFalse(definition.store)
                    row = rendered_inputs.profile.memory_row(name)
                    assert row is not None
                    memory = row.gb * GIGABYTE
                    block = blocks[name]
                    assert isinstance(block, Mapping)
                    environment = block["environment"]
                    loaded = settings.load_settings(environment)
                    self.assertEqual(loaded.model_snapshots, expected)
                    self.assertEqual(block, {
                        "image": reference(target, image_pin(rendered_inputs, parse.PARSE_IMAGE_NAME)),
                        "restart": "unless-stopped",
                        "init": False,
                        "command": ["python", "-m", "gideon.parse"],
                        "working_dir": API_WORKING_DIRECTORY,
                        "user": f"{uid}:{gid}",
                        "read_only": True,
                        "cap_drop": ["ALL"],
                        "security_opt": ["no-new-privileges:true"],
                        "network_mode": "none",
                        "pids_limit": parse.PARSE_PIDS_LIMIT,
                        "tmpfs": [
                            f"{parse.PARSE_SCRATCH_ROOT}:size={parse.PARSE_SCRATCH_BYTES},uid={uid},gid={gid},"
                            "mode=0700,nosuid,nodev,noexec",
                        ],
                        "shm_size": parse.PARSE_SHM_BYTES,
                        "ipc": "private",
                        "sysctls": {"kernel.shm_rmid_forced": "1"},
                        "volumes": [
                            f"{rendered_inputs.checkout}/gideon:{API_MOUNT_TARGET}:ro",
                            f"{weights.MODELS_ROOT}:{weights.MODELS_ROOT}:ro",
                            f"{spool}:{parse.PARSE_SPOOL_MOUNT}",
                        ],
                        "environment": {
                            settings.SOCKET_ENV: str(parse.PARSE_SOCKET_PATH),
                            settings.SCRATCH_ROOT_ENV: str(parse.PARSE_SCRATCH_ROOT),
                            settings.WRITABLE_LOCATIONS_ENV: ",".join(parse.PARSE_WRITABLE_LOCATIONS),
                            settings.MODEL_SNAPSHOTS_ENV: settings.write_model_snapshots(expected),
                            "TZ": rendered_inputs.site.office.timezone,
                        },
                        "labels": {parse.PARSE_SOURCES_DIGEST_LABEL: rendered_inputs.source_digests[name]},
                        "healthcheck": {
                            "test": ["CMD", "python", "-m", "gideon.parse.health"],
                            **{key: parse.PARSE_HEALTHCHECK[key]
                               for key in ("interval", "timeout", "retries", "start_period")},
                        },
                        "stop_grace_period": parse.PARSE_STOP_GRACE_PERIOD,
                        "mem_limit": memory,
                        "memswap_limit": memory + SWAP_CEILING_BYTES,
                    })
                    self.assertIs(block["init"], False)
                    self.assertIs(block["read_only"], True)
                    for forbidden in ("networks", "ports", "secrets", "group_add"):
                        self.assertNotIn(forbidden, block)

    def test_rendered_settings_are_the_parse_servers_settings(self) -> None:
        self.assertEqual(parse.MODEL_SNAPSHOTS_ENV, settings.MODEL_SNAPSHOTS_ENV)
        self.assertEqual(
            (parse.SOCKET_ENV, parse.SCRATCH_ROOT_ENV, parse.WRITABLE_LOCATIONS_ENV),
            (settings.SOCKET_ENV, settings.SCRATCH_ROOT_ENV, settings.WRITABLE_LOCATIONS_ENV),
        )
        blocks = service_blocks(inputs())
        for name in parse.parse_service_names():
            with self.subTest(service=name):
                block = blocks[name]
                assert isinstance(block, Mapping)
                environment = block["environment"]
                loaded = settings.load_settings(environment)
                self.assertEqual(loaded.socket_path, parse.PARSE_SOCKET_PATH)
                self.assertEqual(loaded.scratch_root, parse.PARSE_SCRATCH_ROOT)
                self.assertEqual(loaded.writable_locations, tuple(map(Path, parse.PARSE_WRITABLE_LOCATIONS)))
                self.assertEqual(loaded.socket_path, parse.PARSE_SPOOL_MOUNT / parse.PARSE_SOCKET_NAME)
                self.assertEqual(loaded.socket_path, Path("/spool/parse.sock"))
                self.assertEqual(loaded.scratch_root, Path("/scratch"))
                self.assertEqual(set(loaded.writable_locations), {
                    loaded.scratch_root, loaded.socket_path.parent, Path("/dev/shm"), Path("/dev/mqueue"),
                })

    def test_container_backstops_exceed_the_parse_bounds(self) -> None:
        self.assertGreater(parse.PARSE_SCRATCH_BYTES, limits.SCRATCH_BYTES)
        self.assertGreater(parse.PARSE_PIDS_LIMIT, limits.PROCESSES)
        self.assertGreater(
            float(str(parse.PARSE_HEALTHCHECK["timeout"]).removesuffix("s")),
            limits.STALL_SECONDS,
        )
        self.assertGreater(float(parse.PARSE_STOP_GRACE_PERIOD.removesuffix("s")), limits.STOP_DRAIN_SECONDS)

    def test_each_container_mounts_only_its_own_spool(self) -> None:
        blocks = service_blocks(inputs())
        spools = []
        for name in parse.parse_service_names():
            with self.subTest(service=name):
                block = blocks[name]
                assert isinstance(block, Mapping)
                mounts = [volume.split(":") for volume in block["volumes"]]
                spool, = [Path(source) for source, target, *_ in mounts if target == str(parse.PARSE_SPOOL_MOUNT)]
                self.assertEqual(spool.parent, parse.PARSE_SPOOL_ROOT)
                self.assertNotEqual(spool, parse.PARSE_CLIENT_DIRECTORY)
                self.assertEqual(
                    [Path(source) for source, *_ in mounts
                     if Path(source).is_relative_to(parse.PARSE_SPOOL_ROOT)],
                    [spool],
                )
                spools.append(spool)
        self.assertEqual(tuple(spools), parse.parse_spool_paths())
        self.assertEqual(len(set(spools)), len(spools))
