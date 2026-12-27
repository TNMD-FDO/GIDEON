"""Validate a blind packet's private order key and its digest."""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final
from uuid import UUID

from gideon.evaluation import kept_answers
from gideon.evaluation.evalset import RESEARCH_QA_ID_PATTERN
from gideon.host import models
from gideon.host.render.ci import CI_STACK, PRODUCTION_STACK
from tools import kits
from tools.pairs import (
    ARM_KEYS,
    ARMS,
    ITEM_KEYS,
    KEY_FORMAT,
    KEY_KEYS,
    KINDS,
    READER_PATTERN,
    REHEARSAL,
    key_digest,
)

_FIX: Final = "Use the original order key from the packet build, then retry."


@dataclass(frozen=True, slots=True)
class Arm:
    run_id: str
    run_started_at: datetime
    product_version: str
    stack: str
    kept_pin: kept_answers.KeptPin | None
    kept_file_pin: kept_answers.KeptPin
    generator_repo: str
    generator_revision: str


@dataclass(frozen=True, slots=True)
class Item:
    ordinal: int
    case_id: str
    arm_a: str
    claims: dict[str, tuple[int, ...]]
    content_hash: str


@dataclass(frozen=True, slots=True)
class Key:
    kind: str
    reader: str
    seed: int
    cap: int | None
    incumbent: Arm
    candidate: Arm
    set_digest: str
    pairs: int
    unpaired: int
    names_a_model: int
    items: tuple[Item, ...]
    digest: str


class OrderKeyError(Exception):
    """A refusal with a corrective action and no key contents."""

    def __init__(self, problem: str, fix: str = _FIX) -> None:
        super().__init__(problem)
        self.problem = problem
        self.fix = fix


def _invalid() -> OrderKeyError:
    return OrderKeyError("order key has an invalid shape")


def _pin(value: object) -> kept_answers.KeptPin:
    if (
        not isinstance(value, dict) or tuple(value) != ("lines", "sha256")
        or type(value["lines"]) is not int or value["lines"] < 1 or not kits.is_hex(value["sha256"])
    ):
        raise _invalid()
    return kept_answers.KeptPin(**value)


def _arm(value: object, *, rehearsal: bool) -> Arm:
    if not isinstance(value, dict) or tuple(value) != ARM_KEYS:
        raise _invalid()
    run_id, start, version = value["run_id"], value["run_started_at"], value["product_version"]
    repo, revision = value["generator_repo"], value["generator_revision"]
    if (
        not isinstance(run_id, str) or not isinstance(start, str)
        or not isinstance(version, str) or not version.strip() or any(c in version for c in "\r\n\x00")
        or value["stack"] not in (CI_STACK, PRODUCTION_STACK)
        or not isinstance(repo, str) or not models.HF_REPO.fullmatch(repo)
        or not isinstance(revision, str) or not models.REVISION.fullmatch(revision)
    ):
        raise _invalid()
    started = datetime.fromisoformat(start)
    file_pin = _pin(value["kept_file_pin"])
    recorded = None if value["kept_pin"] is None else _pin(value["kept_pin"])
    if started.utcoffset() is None or (recorded is None and not rehearsal) or (recorded is not None and recorded != file_pin):
        raise _invalid()
    return Arm(str(UUID(run_id)), started, version, value["stack"], recorded, file_pin, repo, revision)


def _items(value: object, count: int) -> tuple[Item, ...]:
    if not isinstance(value, list) or len(value) != count:
        raise _invalid()
    items: list[Item] = []
    seen: set[str] = set()
    for ordinal, raw in enumerate(value, 1):
        if not isinstance(raw, dict) or tuple(raw) != ITEM_KEYS:
            raise _invalid()
        case_id, claims = raw["case_id"], raw["claims"]
        if (
            type(raw["ordinal"]) is not int or raw["ordinal"] != ordinal
            or not isinstance(case_id, str) or case_id in seen
            or not (RESEARCH_QA_ID_PATTERN.fullmatch(case_id) or kept_answers.SYNTHETIC_SYNTHESIS_ID_PATTERN.fullmatch(case_id))
            or raw["arm_a"] not in ARMS or not kits.is_hex(raw["content_hash"])
            or not isinstance(claims, dict) or tuple(claims) != ARMS
        ):
            raise _invalid()
        for points in claims.values():
            if (
                not isinstance(points, list) or any(type(n) is not int or n < 1 for n in points)
                or points != sorted(set(points))
            ):
                raise _invalid()
        seen.add(case_id)
        items.append(Item(ordinal, case_id, raw["arm_a"], {arm: tuple(claims[arm]) for arm in ARMS}, raw["content_hash"]))
    return tuple(items)


def load_key(path: Path) -> Key:
    """Read a current-format key and verify its run identities, deal and digest."""

    try:
        key = kits.read_manifest(
            path, keys=KEY_KEYS, format_field="key_format", format_value=KEY_FORMAT,
            unreadable=lambda: OrderKeyError("order key cannot be read as UTF-8"),
            not_json=lambda: OrderKeyError("order key is not JSON"),
            unsupported_format=lambda: OrderKeyError("unsupported key format", "Build the packet again with this release."),
            invalid_shape=_invalid,
        )
        kind, reader, cap, count = key["kind"], key["reader"], key["cap"], key["pairs"]
        if (
            kind not in KINDS or not isinstance(reader, str) or not READER_PATTERN.fullmatch(reader)
            or type(key["seed"]) is not int or type(count) is not int or count < 1
            or (cap is not None and (type(cap) is not int or cap < 1))
            or any(type(key[name]) is not int or key[name] < 0 for name in ("unpaired", "names_a_model"))
            or not kits.is_hex(key["set_digest"]) or not kits.is_hex(key["digest"])
        ):
            raise _invalid()
        rehearsal = kind == REHEARSAL
        left, right = (_arm(key[name], rehearsal=rehearsal) for name in ARMS)
        if (
            left.run_id == right.run_id or left.stack != right.stack
            or (not rehearsal and (left.generator_repo, left.generator_revision) == (right.generator_repo, right.generator_revision))
        ):
            raise _invalid()
        items = _items(key["items"], count)
        digest = key_digest(key)
    except (RecursionError, ValueError, OverflowError) as error:
        raise _invalid() from error
    if digest != key["digest"]:
        raise OrderKeyError("packet digest does not match the order key")
    return Key(kind, reader, key["seed"], cap, left, right, key["set_digest"], count,
               key["unpaired"], key["names_a_model"], items, digest)
