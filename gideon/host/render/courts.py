"""Render the API's release court names and case-law snapshots."""

import json
from collections.abc import Mapping, Sequence

from gideon.host.courts import CourtMap
from gideon.host.render import Artifact, RenderInputs
from gideon.host.render.api import API_COURTS_PATH, API_SERVICE_NAME, api_enabled


def api_courts_text(
    courts: CourtMap,
    lockfile_courts: Mapping[str, Sequence[str]],
    lockfile_case_law_dates: Mapping[str, str],
) -> str:
    """Emit the court file read by the turn service."""

    lockfiles = {}
    for label, ids in lockfile_courts.items():
        case_law_date = lockfile_case_law_dates.get(label)
        if not case_law_date:
            raise ValueError(
                f"Case-law snapshot date is missing for {label}. "
                "Restore the corpus lockfiles and re-run render from a release checkout."
            )
        lockfiles[label] = {"courts": sorted(ids), "case_law_date": case_law_date}

    document = {
        "format": 2,
        "courts": {
            identifier: {
                "level": court.level, "circuit": court.circuit, "state": court.state, "name": court.name,
            }
            for identifier, court in courts.courts.items()
        },
        "lockfiles": lockfiles,
    }
    return json.dumps(document, sort_keys=True, indent=2) + "\n"


class ApiCourtsArtifact(Artifact):
    """The mounted court file, whose content changes recreate the API."""

    name = "api-courts"
    relative_path = API_COURTS_PATH
    mode = 0o644
    owners = (API_SERVICE_NAME,)

    def applies(self, inputs: RenderInputs) -> bool:
        return api_enabled(inputs.no_gpu)

    def emit(self, inputs: RenderInputs) -> str:
        if inputs.courts is None:
            raise ValueError(
                "Render input court map is missing. Restore courts.yaml and re-run render from a release checkout."
            )
        return api_courts_text(
            inputs.courts, inputs.lockfile_courts or {}, inputs.lockfile_case_law_dates or {},
        )
