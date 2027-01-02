"""The test modules a pull request's hosted gate runs.

These are the modules naming a pin file, a render fixture, or a workflow file,
less the named exclusions. A tripwire under tests holds the lists complete.
"""

from pathlib import Path

from tools.exportboundary import absent_from_export

SELECTED = (
    "test_acceptance",
    "test_acceptancewrap",
    "test_alerts",
    "test_api_contextwindow",
    "test_apply",
    "test_archive_push",
    "test_backup",
    "test_ci_workflow",
    "test_cistack",
    "test_corpus_lockfiles_committed",
    "test_corpus_watch",
    "test_cotenants",
    "test_dispatch",
    "test_drill",
    "test_engine_verify",
    "test_enginesample",
    "test_environment",
    "test_export_boundary",
    "test_export_toolchain_check",
    "test_export_tree_check",
    "test_gpus",
    "test_host_lock",
    "test_host_path_forms",
    "test_host_provision",
    "test_host_steps",
    "test_hostedtoolchain",
    "test_imagebuild",
    "test_imagebuild_resolve",
    "test_images_lock",
    "test_imagestore",
    "test_index_gc",
    "test_index_promote",
    "test_index_reseed",
    "test_index_retire",
    "test_install",
    "test_install_sequence",
    "test_lock_coupling",
    "test_models_lock",
    "test_no_self_update",
    "test_owui",
    "test_pin_selection",
    "test_pinwatch",
    "test_pinwatch_bumped",
    "test_preflight",
    "test_preflight_checks",
    "test_registry_mirror",
    "test_render",
    "test_render_ci",
    "test_render_consumers",
    "test_render_grafana",
    "test_render_grafana_boards",
    "test_render_loki",
    "test_render_model_servers",
    "test_render_owui",
    "test_render_parse",
    "test_render_searxng",
    "test_research_notes",
    "test_restore",
    "test_rotate",
    "test_segmenter_kit",
    "test_servedpins",
    "test_settings",
    "test_toolchain_pins",
    "test_turn_frontend_sockets",
    "test_turn_generator",
    "test_turn_messagebound",
    "test_turns",
    "test_turns_browser",
    "test_turns_door",
    "test_uninstall",
    "test_upgrade",
    "test_venv_build",
    "test_weights",
    "test_window",
    "test_worker_pipeline",
    "test_workflow_shell",
)

EXCLUDED = {
    "test_backup_progress": "The module names its fake host's host.locks and reads no pin file.",
    "test_boards": "The module names its fake host's host.locks and reads no pin file.",
    "test_corpus_cut": "The module reads a pin file as one input of a command test.",
    "test_corpus_install": "The module reads a pin file as one input of a command test.",
    "test_corpus_install_build": "The module reads a pin file as one input of a command test.",
    "test_evaluation_cross_judge_command": "The module reads a pin file as one input of a command test.",
    "test_evaluation_preparation": "The module reads a pin file as one input of a command test.",
    "test_evaluation_run": "The module reads a pin file as one input of a command test.",
    "test_evaluation_sample": "The module reads a pin file as one input of a command test.",
    "test_evaluation_sampling": "The module names a fictitious pin file as one input of the sampling hold.",
    "test_improvement_review": "The module names its fake host's lock_host.locks and reads no pin file.",
    "test_index_build": "The module reads a pin file as one input of a command test.",
    "test_index_coveragestage": "The module reads a pin file as one input of a command test.",
    "test_index_matters": "The module reads a pin file as one input of the ensure's tests.",
    "test_judgments_holegrades": "The module names its fake host's host.locked and reads a fictitious pin file alone.",
    "test_judgments_pool": "The module reads a pin file as one input of a command test.",
    "test_judgments_slice": "The module reads a pin file as one input of a command test.",
    "test_longcontext_kit": "The module names its fake host's host.locks and reads no pin file.",
    "test_menu": "The module names models.lock as a patched read's path and reads no pin file.",
    "test_office_values": "The module walks the whole tree and reads no pinned value.",
    "test_pinwatch_toolchain": "The module writes an empty requirements-dev.txt in its temporary checkout and reads no pin file.",
    "test_render_api": "The module imports the fixture lockfiles' courts as one input of the court file's render.",
    "test_sessionhook": "The module names a render fixture's path as a judged command's text and reads no fixture.",
    "test_smoke_slice": "The module reads a pin file as one input of a command test.",
    "test_synthetic_kit": "The module reads a pin file as one input of a command test.",
    "test_turn_scope": "The module imports the fixture lockfiles' courts as one input of the scope's tests.",
}


def selected_paths(root: Path) -> tuple[Path, ...]:
    """Return the selected modules' paths in order under ``root``.

    A module is dropped only when the export omits it and it is absent; any
    other missing module is kept, so pytest fails on it and the gate is red.
    """

    relatives = (Path("tests") / f"{stem}.py" for stem in SELECTED)
    return tuple(
        root / relative for relative in relatives if not absent_from_export(relative, root)
    )
