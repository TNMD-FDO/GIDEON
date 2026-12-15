"""The terminal command menu and its confirmed child runs."""

import argparse
import os
import shlex
import sys
from collections.abc import Sequence
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TextIO

from gideon.host import agentsession, logs, models, report, startscreen, tree
from gideon.host.index.generations import valid_generation_name
from gideon.host.sysio import MergedStreamingHost, RealHost, TerminalHost
from gideon.host.upgrade import Version

type _Command = tuple[list[str], argparse.Namespace]
_QUIET_PARSE = ContextVar("quiet_parse", default=False)


class _MessageStream(Protocol):
    def write(self, text: str, /) -> object: ...


class CommandParser(argparse.ArgumentParser):
    """Share a quiet parse with subparsers within the current context."""

    def _print_message(self, message: str, file: _MessageStream | None = None) -> None:
        if not _QUIET_PARSE.get():
            super()._print_message(message, file)

    def parse_silently(self, argv: Sequence[str]) -> argparse.Namespace | None:
        """Return parsed arguments, or None when argparse exits."""

        token = _QUIET_PARSE.set(True)
        try:
            return self.parse_args(argv)
        except SystemExit:
            return None
        finally:
            _QUIET_PARSE.reset(token)


class MenuHost(MergedStreamingHost, TerminalHost, Protocol):
    """The host operations for streamed and terminal-attached menu commands."""


@dataclass(frozen=True, slots=True)
class _Step:
    argv: tuple[str, ...]
    entry: startscreen.Entry | None = None


@dataclass(frozen=True, slots=True)
class _StepText:
    text: str
    is_next_step: bool


class _EndSession(Exception):
    """The menu session has ended."""


def _prompt(stdin: TextIO, stdout: TextIO, message: str, *, quit_on_q: bool = True) -> str:
    print(message, end="", file=stdout, flush=True)
    try:
        line = stdin.readline()
    except KeyboardInterrupt:
        line = ""
    answer = line.rstrip("\r\n")
    if not line or (quit_on_q and answer == "q"):
        print(file=stdout)
        raise _EndSession
    return answer


def _number(answer: str, count: int) -> int | None:
    answer = answer.strip()
    if not answer.isdecimal():
        return None
    number = int(answer)
    return number - 1 if 1 <= number <= count else None


def _ask_value(value: startscreen.Value, stdin: TextIO, stdout: TextIO) -> str | None:
    choices = value.choices() if callable(value.choices) else value.choices
    if choices is None:
        prompt = f"Enter {value.label} (b to go back, q to quit): "
    else:
        for number, choice in enumerate(choices, 1):
            print(f"  {number}. {choice}", file=stdout)
        prompt = f"Choose {value.label} by number (b to go back, q to quit): "

    while True:
        answer = _prompt(stdin, stdout, prompt)
        if answer == "b":
            return None
        if choices is None:
            if answer:
                return answer
            print(f"Enter {value.label}, b to go back, or q to quit.", file=stdout)
        else:
            index = _number(answer, len(choices))
            if index is not None:
                return choices[index]
            print("Enter a number from the list, b to go back, or q to quit.", file=stdout)


def _parse(
    parser: CommandParser, argv: Sequence[str], stdout: TextIO | None = None,
) -> argparse.Namespace | None:
    if stdout is None:
        return parser.parse_silently(argv)
    with redirect_stdout(stdout), redirect_stderr(stdout):
        try:
            return parser.parse_args(argv)
        except SystemExit:
            return None


def _guard(parsed: argparse.Namespace) -> startscreen.Guard | None:
    if parsed.command_path == "restore":
        return startscreen.RESTORE_GUARD
    if parsed.command_path == "upgrade":
        return startscreen.ROLLBACK_GUARD if parsed.rollback else startscreen.UPGRADE_GUARD
    return None


def _with_options(
    parser: CommandParser, path: list[str], argv: list[str], parsed: argparse.Namespace,
    stdin: TextIO, stdout: TextIO,
) -> _Command:
    _parse(parser, [*path, "--help"], stdout)
    while True:
        answer = _prompt(stdin, stdout, "Enter options (b to go back, q to quit): ")
        if answer == "b":
            return argv, parsed
        try:
            options = shlex.split(answer)
        except ValueError as exc:
            print(f"Could not read options: {exc}.", file=stdout)
            continue
        amended = [*argv, *options]
        amended_parse = _parse(parser, amended, stdout)
        if amended_parse is not None:
            return amended, amended_parse


def _run_child(
    argv: Sequence[str], parsed: argparse.Namespace, *,
    host: MenuHost, root: Path, stdout: TextIO, sudo: bool,
) -> list[_StepText]:
    child = [sys.executable, "-u"]
    if sys.flags.dont_write_bytecode:
        child.append("-B")
    child.extend(("-m", "gideon", *argv))
    if sudo:
        child.insert(0, "sudo")

    fixes: list[_StepText] = []
    next_steps: list[_StepText] = []
    path = parsed.command_path
    attached = path in startscreen.TERMINAL_COMMANDS
    if attached and agentsession.in_agent_session(host):
        print("This command runs at a terminal outside any agent session.", file=stdout)
        return []

    code = 126
    stream = None
    with ExitStack() as contexts:
        try:
            if attached:
                code = host.run_attached(child, cwd=root, env=os.environ)
            else:
                stream = contexts.enter_context(host.stream_merged(child, cwd=root, env=os.environ))
        except OSError:
            print("The command could not be started.", file=stdout)
        if stream is not None:
            status = path == "status"
            refusal_prefix = f"{report.command_name(path)}:" if path in startscreen.REFUSAL_STEP_COMMANDS else None
            interrupted = False
            code = 130
            while True:
                # The interrupt can land while a line is printed as well as while one is read.
                try:
                    line = next(stream)
                    print(line, end="" if line.endswith("\n") else "\n", file=stdout, flush=True)
                    if refusal_prefix is not None and not line.startswith(refusal_prefix):
                        continue
                    if not status and (command := report.next_step_command(line)) is not None:
                        next_steps.append(_StepText(command, is_next_step=True))
                        continue
                    _, marker, sentence = line.partition("Fix:")
                    if marker:
                        fix = _StepText(sentence.strip(), is_next_step=False)
                        if status:
                            fixes.append(fix)
                        else:
                            fixes[:] = [fix]
                except StopIteration:
                    assert stream.returncode is not None
                    code = stream.returncode
                    break
                except KeyboardInterrupt:
                    if interrupted:
                        break
                    interrupted = True
                    continue

    print(f"\nexit code {code}", file=stdout)
    if code == 0 and next_steps:
        return next_steps
    return fixes


def _entry_command(
    entry: startscreen.Entry, parser: CommandParser, stdin: TextIO, stdout: TextIO,
) -> _Command | None:
    value = entry.value
    while True:
        argv = [*entry.path.split(), *entry.fixed_args]
        if value is not None:
            answer = _ask_value(value, stdin, stdout)
            if answer is None:
                return None
            if value.flag is not None:
                argv.append(value.flag)
            elif answer.startswith("-"):
                argv.append("--")
            argv.append(answer)
        parsed = _parse(parser, argv, stdout)
        if parsed is not None:
            return argv, parsed
        if value is None:
            return None


def _confirm(command: _Command, parser: CommandParser, stdin: TextIO, stdout: TextIO) -> _Command | None:
    argv, parsed = command
    while True:
        guard = _guard(parsed)
        if guard is None:
            confirmation = ""
            prompt = "Enter to run · o for options · b to go back: "
        else:
            print(guard.sentence, guard.runbook, sep="\n", file=stdout)
            confirmation = guard.word
            prompt = f"Type {guard.word} to run · o for options · b to go back: "
        print(f"$ {report.command(shlex.join(argv))}", file=stdout)
        answer = _prompt(stdin, stdout, prompt, quit_on_q=guard is None)
        if answer == "b":
            return None
        if answer == confirmation:
            return argv, parsed
        if answer == "o":
            argv, parsed = _with_options(parser, parsed.command_path.split(), argv, parsed, stdin, stdout)
        elif guard is not None:
            print("Nothing ran.", file=stdout)
            return None
        else:
            print("Press Enter to run, o for options, b to go back, or q to quit.", file=stdout)


def _is_open_value(word: str) -> bool:
    return word.startswith("<") and word.endswith(">")


def _logs_names_known(parsed: argparse.Namespace) -> bool:
    services, units = logs.source_names() if parsed.stack is None else logs.source_names(parsed.stack)
    return all(
        name in services or name in units or _is_open_value(name)
        or (parsed.stack is None and logs.marked_unit_name(name))
        for name in parsed.names
    )


def _optional_value_known(parsed: argparse.Namespace) -> bool:
    if parsed.command_path == "index report":
        name = parsed.generation
        return name is None or _is_open_value(name) or valid_generation_name(name)
    if parsed.command_path == "upgrade":
        tag = parsed.tag
        if tag is None or _is_open_value(tag):
            return True
        try:
            Version.from_tag(tag)
        except ValueError:
            return False
    if parsed.command_path == "models pull":
        candidate = parsed.candidate
        if candidate is not None and not _is_open_value(candidate):
            lock = models.load_models_lock(tree.tree_root() / "models.lock").lock
            return lock is None or lock.candidate(candidate) is not None
    return True


def command_bound(run: Sequence[str], parser: CommandParser) -> int:
    """Count the longest leading command accepted by the parser and its value checks."""

    for end in range(len(run), 0, -1):
        parsed = parser.parse_silently(run[:end])
        if parsed is None or not parsed.command_path:
            continue
        if parsed.command_path == "logs" and not _logs_names_known(parsed):
            continue
        if _optional_value_known(parsed):
            return end
    return 0


def display_command_bound(run: Sequence[str], parser: CommandParser) -> int:
    """Count the command, or its registered path when the arguments do not parse."""

    if end := command_bound(run, parser):
        return end
    current: argparse.ArgumentParser = parser
    for index, word in enumerate(run):
        child = next((
            action.choices[word] for action in current._actions
            if isinstance(action, argparse._SubParsersAction) and word in action.choices
        ), None)
        if child is None:
            return index
        current = child
    return len(run)


def _bound_step(
    run: tuple[str, ...], parser: CommandParser, entries: Sequence[startscreen.Entry],
) -> _Step | None:
    if end := command_bound(run, parser):
        return _Step(run[:end])
    for entry in entries:
        path = tuple(entry.path.split())
        if entry.value is not None and run[:len(path)] == path:
            return _Step(path, entry)
    return None


def _sentence_steps(
    sentence: str, parser: CommandParser, entries: Sequence[startscreen.Entry],
) -> list[_Step]:
    steps = []
    for run in report.command_runs(sentence):
        step = _bound_step(run, parser, entries)
        accepted = 0 if step is None else len(step.argv)
        if any(word.startswith("-") or _is_open_value(word) for word in run[accepted:]):
            return []
        if step is not None:
            steps.append(step)
    return steps


def _next_step(text: str, parser: CommandParser) -> list[_Step]:
    # A next step's line is one whole command: the parser takes every word, and the line is
    # exactly the command shown, so no trailing prose or menu entry stands in for a missing word.
    runs = report.command_runs(text)
    if len(runs) != 1:
        return []
    parsed = _parse(parser, runs[0])
    if parsed is None or not parsed.command_path:
        return []
    if parsed.command_path == "logs" and not _logs_names_known(parsed):
        return []
    step = _Step(runs[0])
    return [step] if _step_display(step) == text else []


def _step_display(step: _Step) -> str:
    words = [word if _is_open_value(word) else shlex.quote(word) for word in step.argv]
    if step.entry is not None:
        words.append(step.entry.hint)
    return report.command(" ".join(words))


def _step_command(step: _Step, parser: CommandParser, stdin: TextIO, stdout: TextIO) -> _Command | None:
    if step.entry is not None:
        return _entry_command(step.entry, parser, stdin, stdout)
    open_values = [(index, word) for index, word in enumerate(step.argv) if _is_open_value(word)]
    while True:
        argv = list(step.argv)
        for index, word in open_values:
            answer = _ask_value(startscreen.Value(word), stdin, stdout)
            if answer is None:
                return None
            argv[index] = answer
        parsed = _parse(parser, argv, stdout)
        if parsed is not None:
            return argv, parsed
        if not open_values:
            return None


def _choose_step(
    suggestions: Sequence[_StepText], parser: CommandParser, entries: Sequence[startscreen.Entry],
    stdin: TextIO, stdout: TextIO,
) -> _Command | None:
    if not suggestions:
        return None
    steps: list[_Step] = []
    for suggestion in suggestions:
        if suggestion.is_next_step:
            named = _next_step(suggestion.text, parser)
        else:
            named = _sentence_steps(suggestion.text, parser, entries)
        if not named:
            print(suggestion.text, file=stdout)
        for step in named:
            steps.append(step)
            display = _step_display(step)
            if not suggestion.is_next_step:
                display += f" — {suggestion.text}"
            print(f"  {len(steps)}. {display}", file=stdout)

    if steps:
        prompt = "Choose a next step by number (Enter for the menu, q to quit): "
        retry = "Enter a number from the list, Enter for the menu, or q to quit."
    else:
        prompt = "Press Enter for the menu or q to quit: "
        retry = "Press Enter for the menu or q to quit."
    while True:
        answer = _prompt(stdin, stdout, prompt)
        if answer == "":
            return None
        index = _number(answer, len(steps))
        if index is not None:
            return _step_command(steps[index], parser, stdin, stdout)
        print(retry, file=stdout)


def _open_entry(
    entry: startscreen.Entry, entries: Sequence[startscreen.Entry], parser: CommandParser, *,
    stdin: TextIO, stdout: TextIO, host: MenuHost, root: Path, sudo: bool,
) -> None:
    command = _entry_command(entry, parser, stdin, stdout)
    while command is not None:
        confirmed = _confirm(command, parser, stdin, stdout)
        if confirmed is None:
            return
        argv, parsed = confirmed
        suggestions = _run_child(argv, parsed, host=host, root=root, stdout=stdout, sudo=sudo)
        if parsed.command_path == "upgrade":
            for suggestion in suggestions:
                print(suggestion.text, file=stdout)
            print(f"Run {report.command()} to start the menu again.", file=stdout)
            raise _EndSession
        command = _choose_step(suggestions, parser, entries, stdin, stdout)


def run_menu(
    parser: CommandParser, *, stdin: TextIO | None = None, stdout: TextIO | None = None,
    host: MenuHost | None = None, tree_root: Path | None = None, uid: int | None = None,
) -> int:
    """Offer the start-screen commands and run them after confirmation."""

    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    io = RealHost() if host is None else host
    root = tree.tree_root() if tree_root is None else tree_root
    sudo = (io.geteuid() if uid is None else uid) != 0 and not report.installed_form()
    entries = tuple(entry for situation in startscreen.SITUATIONS for entry in situation.entries)

    try:
        while True:
            print(startscreen.start_screen(root, numbered=True), file=stdout)
            while True:
                answer = _prompt(stdin, stdout, "Choose a command by number (? for help, q to quit): ")
                if answer == "?":
                    parser.print_help(file=stdout)
                    break
                index = _number(answer, len(entries))
                if index is not None:
                    _open_entry(entries[index], entries, parser, stdin=stdin, stdout=stdout, host=io, root=root, sudo=sudo)
                    break
                print("Enter a number from the list, ? for help, or q to quit.", file=stdout)
    except _EndSession:
        return 0
