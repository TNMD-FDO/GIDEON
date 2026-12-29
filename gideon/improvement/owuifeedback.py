"""The feedback source that reads ratings from the pinned Open WebUI.

It reads the admin ``/feedbacks/list`` route with the break-glass key, 30 rows
per page, and copies six values from each rating. The chat, message, and
model ids must each match the frontend's ID_SHAPE. The optional reason is one
word from a closed list. Comments, tags, raters, and chats are excluded.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, cast

from gideon.host import owui, owuifeedbackshapes, report, secrets, site, tls
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike
from gideon.improvement import sections
from gideon.improvement.feedback import (
    DownReason,
    FeedbackReading,
    FeedbackRecord,
    FeedbackSource,
    Rating,
)

ADMIN_KEY_SECRET: Final[str] = "gideon_admin_api_key"
# The route answers 30 items a page; 100 pages is a starting bound.
FEEDBACK_PAGE_LIMIT: Final[int] = 100
_SITE_FIX: Final[str] = "Correct the site file, then retry."
_FRONTEND_FIX: Final[str] = "Check Open WebUI availability, then retry."
_BOUND_FIX: Final[str] = (
    "Raise FEEDBACK_PAGE_LIMIT in gideon/improvement/owuifeedback.py in a release, then retry."
)


def _key_fix() -> str:
    return f"Run {report.command('apply')}, which mints the key, then retry."


def _host_fix(host: Host, fix: str) -> str:
    # The site file and the key may be root's alone, and proposals runs its
    # other sections without root; as root, the file's own fix stands.
    return sections.read_fix() if host.geteuid() != 0 else fix


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def decode_rating(value: object) -> Rating | None:
    """Return the known direction for an integer rating, excluding booleans."""

    return cast(Rating | None, owuifeedbackshapes.decode_rating(value))


def decode_reason(rating: Rating, value: object) -> DownReason | None:
    """Return the stored reason when it is a listed word on a down rating."""

    return cast(DownReason | None, owuifeedbackshapes.decode_reason(rating, value))


def _record(listed: owuifeedbackshapes.ListedItem) -> FeedbackRecord | None:
    if listed.type != owuifeedbackshapes.RATING_TYPE:
        return None
    rating = decode_rating(listed.rating)
    if rating is None:
        return None
    created_at = listed.created_at
    if isinstance(created_at, bool) or not isinstance(created_at, int):
        return None
    chat_id = _text(listed.chat_id)
    message_id = _text(listed.message_id)
    model_id = _text(listed.model_id)
    if chat_id is None or message_id is None or model_id is None:
        return None
    if not all(owuifeedbackshapes.ID_SHAPE.fullmatch(value) for value in (chat_id, message_id, model_id)):
        return None
    reason = decode_reason(rating, listed.reason)
    return FeedbackRecord(rating, chat_id, message_id, model_id, created_at, reason)


def decode_items(items: Sequence[object], *, model_id: str | None = None) -> FeedbackReading:
    """Decode ratings for the requested model or all models when unspecified.

    Count unidentified models as unreadable because they may belong to the
    requested model.
    """

    records: list[FeedbackRecord] = []
    skipped = 0
    for item in items:
        listed = owuifeedbackshapes.read_listed_item(item)
        if model_id is not None:
            listed_model = _text(listed.model_id)
            if listed_model is None:
                skipped += 1
                continue
            if listed_model != model_id:
                continue
        record = _record(listed)
        if record is None:
            skipped += 1
        else:
            records.append(record)
    return FeedbackReading(tuple(records), skipped)


def _envelope(body: object) -> tuple[Sequence[object], int] | Problem:
    envelope = owuifeedbackshapes.read_envelope(body)
    if envelope is None:
        return Problem(
            f"Open WebUI answered {owuifeedbackshapes.FEEDBACK_LIST_ROUTE} without its items and total.",
            f"Run {report.command('apply')} to converge the pinned frontend, then retry.",
        )
    return envelope


def decode_page(body: object) -> FeedbackReading | Problem:
    """Decode the rating records from one list response."""

    envelope = _envelope(body)
    if isinstance(envelope, Problem):
        return envelope
    return decode_items(envelope[0])


def _walk(client: owui.Client, *, model_id: str | None = None) -> FeedbackReading | Problem:
    # A rating created or updated mid-walk shifts the pages, so an item whose
    # frontend id was already listed is dropped and the walk runs on to the
    # total or an empty page.
    seen: set[str] = set()
    fresh: list[object] = []
    for page in range(1, FEEDBACK_PAGE_LIMIT + 1):
        response = client.request("GET", owuifeedbackshapes.page_path(page))
        if not 200 <= response.status < 300:
            return Problem(
                f"Open WebUI answered {owuifeedbackshapes.FEEDBACK_LIST_ROUTE} with HTTP {response.status}.",
                _FRONTEND_FIX,
            )
        envelope = _envelope(response.body)
        if isinstance(envelope, Problem):
            return envelope
        items, total = envelope
        if not items:
            break
        for item in items:
            identifier = _text(owuifeedbackshapes.read_listed_item(item).id)
            if identifier is not None:
                if identifier in seen:
                    continue
                seen.add(identifier)
            fresh.append(item)
        if len(fresh) >= total:
            break
    else:
        return Problem(
            f"Open WebUI's feedback list ran past {FEEDBACK_PAGE_LIMIT} pages "
            f"({len(fresh)} items read).",
            _BOUND_FIX,
        )
    return decode_items(fresh, model_id=model_id)


def load_config(host: Host, site_path: PathLike) -> site.SiteConfig | Problem:
    """Load the site config or return its refusal with the fix for this user."""

    loaded = site.load_site(Path(site_path), host=host)
    if loaded.errors or loaded.config is None:
        problem = site.render_errors(loaded.errors) or "site file could not be loaded."
        return Problem(problem, _host_fix(host, _SITE_FIX))
    return loaded.config


def read_loaded(
    host: Host,
    config: site.SiteConfig,
    client_factory: Callable[..., owui.Client] | None = None,
    *,
    model_id: str | None = None,
) -> FeedbackReading | Problem:
    """Read listed ratings through the configured ingress with the admin key."""

    secret = secrets.read_secret(host, ADMIN_KEY_SECRET)
    if not secret.ok or secret.value is None:
        if secret.missing:
            return Problem("the break-glass API key is missing.", _key_fix())
        problem = secret.problem or "the break-glass API key is unavailable."
        return Problem(problem, _host_fix(host, secret.fix or _key_fix()))

    make_client = client_factory or owui.ingress_client_factory(
        config.hostname, ca_path=tls.CA_PATH
    )
    try:
        return _walk(make_client(api_key=secret.value), model_id=model_id)
    except owui.OwuiError as exc:
        return Problem(exc.problem, exc.fix or _FRONTEND_FIX)
    except OSError:
        return Problem(
            f"Open WebUI request failed for {owuifeedbackshapes.FEEDBACK_LIST_ROUTE}.",
            _FRONTEND_FIX,
        )


def read(
    host: Host,
    site_path: PathLike,
    client_factory: Callable[..., owui.Client] | None = None,
) -> FeedbackReading | Problem:
    """Read every rating the frontend lists, over the ingress with the admin key."""

    config = load_config(host, site_path)
    if isinstance(config, Problem):
        return config
    return read_loaded(host, config, client_factory)


@dataclass(frozen=True, slots=True)
class _BoundSource:
    host: Host
    site_path: PathLike
    client_factory: Callable[..., owui.Client] | None

    def read(self) -> FeedbackReading | Problem:
        return read(self.host, self.site_path, self.client_factory)


def source(
    host: Host,
    site_path: PathLike,
    client_factory: Callable[..., owui.Client] | None = None,
) -> FeedbackSource:
    """Bind a read to the seam; nothing is read until ``read`` is called."""

    return _BoundSource(host, site_path, client_factory)
