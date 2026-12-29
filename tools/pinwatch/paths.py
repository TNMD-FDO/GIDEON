"""The development checkout's paths the pin watch reads.

The pin watch runs on hosted CI from the development repository alone, where
the research notes and the runbooks its pull requests point at exist. This
module is their paths' one home in the package. The public export leaves some
of them behind, so the rule that no kept file cites what the export omits
exempts this module as it exempts the export boundary's own files.
"""

from typing import Final, Literal

RESEARCH_NOTES_PATH: Final = "docs/research"
APP_SETUP_RUNBOOK_PATH: Final = "docs/runbooks/pin-watch-app-setup.md"
CI_RUNNER_RUNBOOK_PATH: Final = "docs/runbooks/ci-runner.md"
RELEASE_FILES_RUNBOOK_PATH: Final = "docs/runbooks/release-files.md"
TOOLCHAIN_PINS_PATH: Final = "tools/hostedtoolchain/pins"
TOOLCHAIN_CHECK_PATH: Final = "bin/export-toolchain-check"

LockName = Literal[
    "images.lock",
    "host.lock",
    "models.lock",
]
