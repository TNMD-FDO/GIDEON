"""The suite's two process-wide rules, each set once here.

Git auto-maintenance stays out of test subprocesses: a detached maintenance
process can still write under a fixture's .git/objects when its temporary
directory is removed, and this hook is the suite's one home for preventing that
work.

No test leaves the process environment other than it found it: each test's
environment is read before its setup and compared after its teardown, and a
difference fails that test's teardown by key name, never value, then is put
back, so a leak is red at its cause rather than in whichever later test on the
same worker reads the key.
"""

import os
from collections.abc import Generator, MutableMapping

import pytest

# pytest sets and clears this itself around every phase.
_PYTEST_OWNED = frozenset({"PYTEST_CURRENT_TEST"})
_ENVIRONMENT = pytest.StashKey[dict[str, str]]()


def disable_git_auto_maintenance(environment: MutableMapping[str, str]) -> None:
    """Append the git setting after inherited entries unless it is already last."""

    raw_count = environment.get("GIT_CONFIG_COUNT", "0")
    if not raw_count.isascii() or not raw_count.isdecimal():
        raise ValueError(
            "GIT_CONFIG_COUNT must be a non-negative integer; set it to the "
            "number of entries or unset it."
        )
    count = int(raw_count)
    for index in range(count - 1, -1, -1):
        if environment.get(f"GIT_CONFIG_KEY_{index}") == "maintenance.auto":
            if environment.get(f"GIT_CONFIG_VALUE_{index}") == "false":
                return
            break
    environment[f"GIT_CONFIG_KEY_{count}"] = "maintenance.auto"
    environment[f"GIT_CONFIG_VALUE_{count}"] = "false"
    environment["GIT_CONFIG_COUNT"] = str(count + 1)


def pytest_configure(config: object) -> None:
    """Set the rule before pytest imports any test module."""

    disable_git_auto_maintenance(os.environ)


def _environment() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in _PYTEST_OWNED}


def environment_leak(before: dict[str, str], after: dict[str, str]) -> str | None:
    """Name the keys a test removed, added, or changed, never their values."""

    removed = sorted(set(before) - set(after))
    added = sorted(set(after) - set(before))
    changed = sorted(key for key in set(before) & set(after) if before[key] != after[key])
    if not (removed or added or changed):
        return None
    parts = [
        f"{label} {', '.join(keys)}"
        for label, keys in (("removed", removed), ("added", added), ("changed", changed))
        if keys
    ]
    return (
        "this test left os.environ changed: " + "; ".join(parts) + ". Fix: patch the "
        "environment with patch.dict(os.environ) or monkeypatch so it is restored, "
        "and enter that patch on the running test when a borrowed TestCase's setUp "
        "sets it, since a case that never runs cannot restore it."
    )


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> Generator[None, None, None]:
    item.stash[_ENVIRONMENT] = _environment()
    return (yield)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None) -> Generator[None, None, None]:
    result = yield
    before = item.stash.get(_ENVIRONMENT, None)
    if before is None:
        return result
    leak = environment_leak(before, _environment())
    if leak is not None:
        for key in set(os.environ) - set(before) - _PYTEST_OWNED:
            del os.environ[key]
        os.environ.update(before)
        pytest.fail(leak, pytrace=False)
    return result
