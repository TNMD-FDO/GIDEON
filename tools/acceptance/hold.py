"""Publish the VM's SSH identity and wait for release or expiry before teardown."""

from typing import Final

from gideon.host.report import StageResult, print_stage
from tools.acceptance.context import HarnessContext
from tools.acceptance.seed import SESSION_ACCOUNT

HOLD_START: Final = "holding VM"
HOLD_END: Final = "hold ended"


def wait(ctx: HarnessContext, seconds: int) -> StageResult:
    """Keep the VM and its services up until the caller interrupts or time runs out."""

    if not ctx.address:
        return StageResult("hold", False, "no VM lease", "Run through boot before holding.")
    known_hosts = ctx.spec.run_dir / "known_hosts"
    fix = "Check ssh-keygen and the run's known_hosts after boot, then retry acceptance."
    try:
        result = ctx.host.run(["ssh-keygen", "-l", "-f", str(known_hosts)])
    except OSError:
        return StageResult("hold", False, "could not run ssh-keygen", fix)
    if result.returncode != 0:
        return StageResult("hold", False, "could not fingerprint the VM's host keys", fix)

    fingerprints = []
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) < 3 or not fields[1].startswith("SHA256:"):
            return StageResult("hold", False, "unreadable host key fingerprint", fix)
        fingerprints.append(f"{fields[1]} {fields[-1]}")
    if not fingerprints:
        return StageResult("hold", False, "no host key recorded", fix)

    detail = f"{HOLD_START} {SESSION_ACCOUNT}@{ctx.address} for {seconds} s, {', '.join(fingerprints)}"
    deadline = ctx.clock() + seconds
    try:
        print_stage(StageResult("hold", True, detail, ""))
        while (remaining := deadline - ctx.clock()) > 0:
            ctx.sleep(remaining)
    except KeyboardInterrupt:
        return StageResult("hold", True, f"{HOLD_END} by caller", "")
    return StageResult("hold", True, f"{HOLD_END} at the bound", "")
