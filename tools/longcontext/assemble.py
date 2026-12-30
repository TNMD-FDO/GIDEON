"""Measure native-length prompts on the served tokenizer without sending completions."""

import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO, cast

from gideon.evaluation import evalset, longcontext, longcontext_slice, sampling
from gideon.host import nogpu, stack
from gideon.host.render.engine import GENERATOR
from gideon.host.sysio import PathLike, RealHost
from tools import kits
from tools.kits import DraftError, DraftHost
from tools.longcontext import draw
from tools.synthetic import draft


def _load(root: Path, requested: Sequence[str]) -> tuple[evalset.LoadedSet, list[longcontext.Case]]:
    loaded = evalset.load_set(root).loaded
    if loaded is None:
        raise DraftError("load", "evaluation set cannot be loaded", "Restore the evaluation set and retry.")
    active = {key for key in loaded.active_ids if loaded.cases_by_id[key]["suite"] == longcontext.SUITE}
    if not active or not active.issuperset(requested):
        raise DraftError("load", "no active cases or an unknown case was requested",
                         "Choose active long-context case ids and retry.")
    return loaded, [longcontext.read_case(loaded.cases_by_id[key]) for key in sorted(requested or active)]


def _run(io: DraftHost, *, root: Path, rendered_dir: PathLike, site_path: PathLike, models_path: PathLike,
         length: int, requested: Sequence[str], force: bool, now: Callable[[], datetime],
         sleep: Callable[[float], None], stdout: TextIO) -> int:
    if io.geteuid() != 0 or nogpu.is_no_gpu_host(io):
        raise DraftError("start", "a GPU host and root privileges are required",
                         sampling.no_gpu_fix("the assembly with sudo"))
    print(f"start length {length}", file=stdout, flush=True)
    with draw.engine_stage(
        io, "assemble", "the assembly", rendered_dir=rendered_dir, site_path=site_path, models_path=models_path,
        now=now, force=force, sleep=sleep, stdout=stdout,
    ) as (checked, _window):
        loaded, cases = _load(root, requested)
        print(f"load cases {len(cases)}", file=stdout, flush=True)
        gather = longcontext_slice.gather_opinions(io, rendered_dir, cases, loaded)
        engine_fix = f"Run {stack.logs_fix(rendered_dir, GENERATOR.service_name)}, then retry."
        failed = False
        for case in cases:
            if now() >= checked.end:
                raise DraftError("cases", "the window ended before assembly finished",
                                 "Retry during the next quiet window.")
            opinions = gather if isinstance(gather, str) else gather(case)
            prompt: longcontext.SizedPrompt | str
            if isinstance(opinions, str):
                prompt = opinions
            else:
                prompt = longcontext_slice.size_prompt(
                    io, rendered_dir, checked.target.served_model_name, case, opinions, length, length, engine_fix,
                )
            if isinstance(prompt, str):
                print(f"cases {case.id} {prompt}", file=stdout, flush=True)
                failed = True
                continue
            print(
                f"cases {case.id} tokens {prompt.tokens} band {prompt.floor}-{prompt.target} "
                f"fillers {len(prompt.sent) - 1} skipped {prompt.skipped} cut {int(prompt.cut)} "
                f"rounds {prompt.rounds} depth {prompt.depth_reached:.3f}",
                file=stdout, flush=True,
            )
            if not prompt.floor <= prompt.tokens <= prompt.target:
                failed = True
        return int(failed)


def main(argv: Sequence[str] | None = None, *, host: DraftHost | None = None,
         root: Path | None = None, rendered_dir: PathLike = draft.RENDERED_DIR,
         site_path: PathLike = draft.SITE_PATH, models_path: PathLike | None = None,
         clock: Callable[[], datetime] | None = None, sleep: Callable[[float], None] = time.sleep,
         stdout: TextIO | None = None, stderr: TextIO | None = None) -> int:
    """Check selected active cases under the engine lock."""
    output = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr
    parser = kits.ArgumentParser("longcontext assemble", errors,
                                 "start refused: invalid assembly arguments\nFix: Check the length and case flags.")
    parser.add_argument("--length", required=True, type=int, choices=tuple(longcontext.LENGTHS.values()))
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--force", action="store_true")
    try:
        args = parser.parse_args(argv)
        if len(args.case) != len(set(args.case)):
            parser.error("duplicate case")
    except SystemExit as error:
        return int(error.code) if isinstance(error.code, int) else 2
    checkout = draft.DEFAULT_ROOT if root is None else root
    try:
        return _run(
            cast(DraftHost, RealHost()) if host is None else host, root=checkout / evalset.SET_ROOT,
            rendered_dir=rendered_dir, site_path=site_path,
            models_path=checkout / "models.lock" if models_path is None else models_path,
            length=args.length, requested=args.case, force=args.force, now=clock or (lambda: datetime.now(UTC)),
            sleep=sleep, stdout=output,
        )
    except DraftError as error:
        print(f"{error.stage} refused: {error.problem}", file=errors)
        print(f"Fix: {error.fix}", file=errors)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
