"""Read, validate, pin, and atomically write kept synthesis answers and their generator's identity."""

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Final, TypeGuard

from gideon.evaluation.evalset import RESEARCH_QA_ID_PATTERN
from gideon.evaluation.judge import FAILURE_MODES, REASON_MAX_LENGTH
from gideon.host import models

FORMAT: Final[int] = 2  # exempt: the header pins the generator that wrote the answers.


@dataclass(frozen=True, slots=True)
class KeptHeader:
    format: int
    run_id: str
    slice: str
    judge_prompt: str
    product_version: str
    generator_repo: str
    generator_revision: str


@dataclass(frozen=True, slots=True)
class KeptPassage:
    number: int
    chunk_id: str
    doc_id: str
    caption: str = field(repr=False)
    text: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class KeptAnswer:
    case_id: str
    repeat: int
    message_id: str
    question: str = field(repr=False)
    reference: str = field(repr=False)
    answer: str = field(repr=False)
    passages: tuple[KeptPassage, ...] = field(repr=False)
    judge: Mapping[str, object] = field(repr=False)


@dataclass(frozen=True, slots=True)
class KeptPin:
    lines: int
    sha256: str


@dataclass(frozen=True, slots=True)
class Finding:
    line: int
    key: str
    kind: str

    def __str__(self) -> str:
        return f"line {self.line}, {self.key}: {self.kind}"


@dataclass(frozen=True, slots=True)
class KeptReadResult:
    """The validated file and its pin, or all findings from the read."""

    header: KeptHeader | None = None
    answers: tuple[KeptAnswer, ...] = ()
    pin: KeptPin | None = None
    findings: tuple[Finding, ...] = ()


class KeptWriteError(ValueError):
    """A content-free refusal to publish the file."""

    def __init__(self, findings: tuple[Finding, ...], fix: str) -> None:
        self.findings = findings
        self.fix = fix
        super().__init__("\n".join(map(str, findings)))


def _text(value: object) -> TypeGuard[str]:
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def _identifier(value: object) -> TypeGuard[str]:
    return _text(value) and bool(value.strip())


def _positive_int(value: object) -> TypeGuard[int]:
    return type(value) is int and value >= 1


type _Fields = Mapping[str, Callable[[object], bool]]

_HEADER_FIELDS: _Fields = {
    "format": lambda value: type(value) is int and value == FORMAT,
    "run_id": _identifier,
    "slice": _identifier,
    "judge_prompt": _identifier,
    "product_version": _identifier,
    "generator_repo": lambda value: isinstance(value, str) and models.HF_REPO.fullmatch(value) is not None,
    "generator_revision": lambda value: isinstance(value, str) and models.REVISION.fullmatch(value) is not None,
}
_PASSAGE_FIELDS: _Fields = {
    "number": _positive_int,
    "chunk_id": _identifier,
    "doc_id": _identifier,
    "caption": _text,
    "text": _text,
}
# The synthetic synthesis series, a copy of synthetic.synthetic_id_pattern("synthesis")
# held equal by test, since that module reaches the host and the worker.
SYNTHETIC_SYNTHESIS_ID_PATTERN: Final = re.compile(r"research-qa-synthesis-[0-9]{3,}")


def _case_id(value: object) -> TypeGuard[str]:
    # Held to the set's two id shapes, so a refusal may print a case id and never a text.
    return isinstance(value, str) and any(
        pattern.fullmatch(value) is not None for pattern in (RESEARCH_QA_ID_PATTERN, SYNTHETIC_SYNTHESIS_ID_PATTERN)
    )


_ANSWER_FIELDS: _Fields = {
    "case_id": _case_id,
    "repeat": _positive_int,
    "message_id": _identifier,
    "question": _text,
    "reference": _text,
    "answer": _text,
    "passages": lambda value: isinstance(value, list),
    "judge": lambda value: isinstance(value, dict),
}
_GRADED_FIELDS: _Fields = {
    "prompt": _identifier,
    "score": lambda value: type(value) is int and 0 <= value <= 3,
    "reason": lambda value: _identifier(value) and len(value) <= REASON_MAX_LENGTH,
    "failure_modes": lambda value: isinstance(value, list) and all(mode in FAILURE_MODES for mode in value),
}
_FAILED_FIELDS: _Fields = {"prompt": _identifier, "failed": _identifier, "detail": _text}
_JUDGE_OPTIONAL_FIELDS: _Fields = {"retry_seed": lambda value: type(value) is int and value >= 0}


@dataclass(slots=True)
class _Line:
    number: int
    findings: list[Finding]

    def add(self, key: str, kind: str) -> None:
        self.findings.append(Finding(self.number, key, kind))

    def validate(
        self, value: dict[str, Any], required: _Fields, *, key: str = "", optional: _Fields | None = None,
    ) -> None:
        allowed = required if optional is None else {**required, **optional}
        if value.keys() - allowed.keys():
            self.add(key or "row", "unexpected key")
        for name, check in allowed.items():
            location = f"{key}.{name}" if key else name
            if name not in value:
                if name in required:
                    self.add(location, "missing key")
            elif not check(value[name]):
                self.add(location, "invalid value")

    def answer(
        self, value: dict[str, Any], seen: set[tuple[str, int]], judge_prompt: str | None,
    ) -> KeptAnswer | None:
        before = len(self.findings)
        self.validate(value, _ANSWER_FIELDS)
        case_id, repeat = value.get("case_id"), value.get("repeat")
        if _case_id(case_id) and _positive_int(repeat):
            identity = (case_id, repeat)
            if identity in seen:
                self.add("case_id, repeat", "duplicate case and repeat")
            seen.add(identity)

        grading = value.get("judge")
        if isinstance(grading, dict):
            required = _FAILED_FIELDS if "failed" in grading else _GRADED_FIELDS
            self.validate(grading, required, key="judge", optional=_JUDGE_OPTIONAL_FIELDS)
            prompt = grading.get("prompt")
            if judge_prompt is not None and _identifier(prompt) and prompt != judge_prompt:
                self.add("judge.prompt", "differs from header")

        passages: list[KeptPassage] = []
        previous = 0
        raw_passages = value.get("passages")
        if isinstance(raw_passages, list):
            for ordinal, passage in enumerate(raw_passages, 1):
                key = f"passages[{ordinal}]"
                if not isinstance(passage, dict):
                    self.add(key, "expected an object")
                    continue
                passage_before = len(self.findings)
                self.validate(passage, _PASSAGE_FIELDS, key=key)
                number = passage.get("number")
                if _positive_int(number):
                    if number <= previous:
                        self.add(f"{key}.number", "out of order")
                    previous = number
                if len(self.findings) == passage_before:
                    passages.append(KeptPassage(**passage))

        if len(self.findings) != before:
            return None
        return KeptAnswer(**{**value, "passages": tuple(passages)})


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON key")
    return value


def pin(data: bytes) -> KeptPin:
    """Count the header and answer lines and hash the file's exact bytes."""

    lines = data.count(b"\n") + bool(data and not data.endswith(b"\n"))
    return KeptPin(lines, hashlib.sha256(data).hexdigest())


def _parse(data: bytes) -> KeptReadResult:
    if not data:
        return KeptReadResult(findings=(Finding(1, "header", "missing line"),))

    findings: list[Finding] = []
    header: KeptHeader | None = None
    judge_prompt: str | None = None
    answers: list[KeptAnswer] = []
    seen: set[tuple[str, int]] = set()
    for number, raw in enumerate(data.removesuffix(b"\n").split(b"\n"), 1):
        line = _Line(number, findings)
        try:
            value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
        except UnicodeError:
            line.add("row", "invalid UTF-8")
            continue
        except (ValueError, RecursionError):
            line.add("row", "invalid JSON or duplicate key")
            continue
        if not isinstance(value, dict):
            line.add("row", "expected an object")
        elif number == 1:
            line.validate(value, _HEADER_FIELDS)
            prompt = value.get("judge_prompt")
            if _identifier(prompt):
                judge_prompt = prompt
            if not findings:
                header = KeptHeader(**value)
        else:
            answer = line.answer(value, seen, judge_prompt)
            if answer is not None:
                answers.append(answer)

    if findings:
        return KeptReadResult(findings=tuple(findings))
    return KeptReadResult(header, tuple(answers), pin(data))


def read(path: str | Path) -> KeptReadResult:
    """Read the whole file and validate it without exposing any field values."""

    try:
        data = Path(path).read_bytes()
    except (OSError, ValueError):
        return KeptReadResult(findings=(Finding(0, "file", "cannot read"),))
    return _parse(data)


def _document(value: object) -> dict[str, object]:
    if isinstance(value, (KeptHeader, KeptAnswer, KeptPassage)):
        return {item.name: getattr(value, item.name) for item in fields(value)}
    if isinstance(value, Mapping):
        return dict(value)
    raise TypeError("expected a kept record or mapping")


def _encode(record: KeptHeader | KeptAnswer) -> bytes:
    try:
        return json.dumps(record, default=_document, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        # An invalid line still takes its place in the shared validator.
        return b""


def write(path: str | Path, header: KeptHeader, answers: Iterable[KeptAnswer]) -> KeptPin:
    """Validate and atomically publish a mode-0600 file, then return its pin."""

    data = _encode(header) + b"\n" + b"".join(_encode(answer) + b"\n" for answer in answers)
    checked = _parse(data)
    if checked.findings:
        raise KeptWriteError(checked.findings, "Correct the kept answers and retry.")
    assert checked.pin is not None

    # A kept file is never replaced: its run's pin can detect a lost file but
    # never recover its texts, so the publish links without overwriting.
    try:
        target = Path(path)
        with tempfile.NamedTemporaryFile(dir=target.parent) as temporary:
            os.fchmod(temporary.fileno(), 0o600)
            temporary.write(data)
            temporary.flush()
            os.fsync(temporary.fileno())
            os.link(temporary.name, target)
    except FileExistsError:
        raise KeptWriteError((Finding(0, "file", "already exists"),), "Choose a new path for this run's kept answers.") from None
    except (OSError, ValueError):
        raise KeptWriteError((Finding(0, "file", "cannot write"),), "Use a writable path and retry.") from None
    return checked.pin
