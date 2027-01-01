"""Report document readiness across the matters verified for one request."""

from functools import partial
from typing import Final, get_args

from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from gideon.api import judged
from gideon.api.settings import Settings
from gideon.turn import admission, auditlog, caller, measures, readycount
from gideon.turn.endpoint import TurnClients, read_body, refusal_response
from gideon.turn.generation import Connect
from gideon.turn.states import RequestWord, State, TurnFailure

STATUS_PATH: Final = "/status"
# exempt: a display bound for failed entries in each matter.
STATUS_FAILED_LIMIT: Final = 50


async def _admit(request: Request, claimed: str) -> caller.Floor:
    """Keep the token within admission and require a named matter for either claim."""
    fields = admission.request_fields(await read_body(request))
    for key in fields:
        if key not in ("kb_ids", "session_token"):
            # Only the fixed request vocabulary can reach a refusal or its log line.
            word = next((known for known in get_args(RequestWord) if known == key), None)
            raise TurnFailure(State.INVALID_REQUEST, word)
    ids = admission.kb_ids(fields)
    if not ids:
        raise TurnFailure(State.INVALID_REQUEST, "kb_ids")
    # An omitted token is absent and refused as an incident; any other non-string is a malformed body.
    token = fields.get("session_token")
    if "session_token" in fields and not isinstance(token, str):
        raise TurnFailure(State.INVALID_REQUEST, "session_token")
    clients: TurnClients = request.app.state.turn_clients
    admitted = await caller.admit_caller(claimed, token, ids, clients.frontend)
    return admitted.floor


def _matter(group: readycount.Group) -> dict[str, object]:
    return {
        **group.counts.provenance(),
        "failed_documents": [
            {"name": entry.name, "container": entry.container, "reasons": dict(entry.reasons)}
            for entry in group.failed
        ],
        "failed_more": dict(group.failed_more),
    }


class MatterStatusEndpoint:
    """Read every granted matter and the distinct total from a single snapshot."""

    def __init__(self, settings: Settings, *, connect: Connect | None = None, audit_connect: Connect | None = None) -> None:
        self._settings = settings
        self._connect = connect
        self._write_audit = (
            auditlog.write_row if audit_connect is None else partial(auditlog.write_row, connect=audit_connect)
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        settings = self._settings
        claimed: str | None = None
        chat_id: str | None = None
        try:
            claimed = judged.source_for_header(request.headers.getlist(settings.source_header), settings.eval_identity)
            chat_id = judged.id_for_header(request.headers.getlist(settings.chat_header))
            floor = await _admit(request, claimed)
            async with readycount.opened(settings.record, floor.granted, STATUS_FAILED_LIMIT, connect=self._connect) as reader:
                facts = reader.facts
            response = JSONResponse({
                "matters": {kb: _matter(group) for kb, group in facts.by_kb.items()},
                "all": facts.all.counts.provenance(),
            })
        except ClientDisconnect:
            return
        except Exception as error:  # noqa: BLE001 - unexpected failures disclose the exception class alone.
            collector: measures.TurnMeasures | None = getattr(request.app.state, "turn_measures", None)
            response = await refusal_response(error, claimed, chat_id, partial(self._write_audit, collector=collector))
        await response(scope, receive, send)
