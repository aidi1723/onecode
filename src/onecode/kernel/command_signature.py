"""Normalise a shell command into a stall-guard signature.

The stagnation guard needs to answer one question: *is this the same thing the
agent already tried, and did the workspace change since?* Matching the literal
argv answers it badly - ``pytest -q``, ``pytest tests/ -q`` and
``python3 -m pytest -q`` are the same attempt, but three different strings, so
each got its own failure counter and the guard never fired.

The signature is deliberately **medium-grained**:

* runner wrappers are unwrapped (``python3 -m pytest`` -> ``pytest``);
* presentation flags are dropped (``-q``, ``--tb=short``, ``--color=no``);
* paths are canonicalised (``./tests/`` -> ``tests``) and sorted;
* a bare test runner is folded onto the same default target as an explicit
  ``tests`` / ``.``, because pytest collects the same suite either way.

What is **kept**: the program name, every path-like target, and every flag that
changes *what runs* (``-k``, ``-m``, ``-o``, ``--maxfail``, unittest's ``-s``).
So ``pytest -k pricing`` and ``pytest -k order`` stay distinct, as do
``pytest tests/test_pricing.py`` and ``pytest tests/test_order.py`` - switching
to a different target is a legitimate new hypothesis, not a repeat.

Presentation flags are only stripped for known test runners. For anything else
(``git``, ``ls``, a build script) the arguments are kept verbatim, because we
have no basis for calling a flag cosmetic.

This is a signature for loop detection only. Nothing here gates execution.
"""

from __future__ import annotations

from typing import Final

PYTHON_LAUNCHERS: Final[frozenset[str]] = frozenset({
    "python", "python3", "py", "python3.11", "python3.12", "python3.13",
})

TEST_RUNNERS: Final[frozenset[str]] = frozenset({"pytest", "py.test", "unittest", "nose2", "tox", "nox"})

# Flags that only affect reporting, per runner. Anything not listed here is kept.
PRESENTATION_FLAGS: Final[dict[str, frozenset[str]]] = {
    "pytest": frozenset({
        "-q", "-qq", "-qqq", "-v", "-vv", "-s", "--quiet", "--verbose",
        "--disable-warnings", "--no-header", "--no-summary",
    }),
    "py.test": frozenset({
        "-q", "-qq", "-qqq", "-v", "-vv", "-s", "--quiet", "--verbose",
        "--disable-warnings", "--no-header", "--no-summary",
    }),
    "unittest": frozenset({"-v", "--verbose", "-q", "--quiet"}),
    "tox": frozenset({"-q", "-v"}),
    "nox": frozenset({"-q", "-v"}),
}

# Presentation flags that swallow the following token as their value.
PRESENTATION_VALUE_FLAGS: Final[dict[str, frozenset[str]]] = {
    "pytest": frozenset({"--tb", "--color"}),
    "py.test": frozenset({"--tb", "--color"}),
    "unittest": frozenset(),
    "tox": frozenset(),
    "nox": frozenset(),
}

# ``--flag=value`` forms of the dropped flags.
PRESENTATION_VALUE_PREFIXES: Final[tuple[str, ...]] = ("--tb=", "--color=")

# Targets that mean "the default suite" for a bare test runner.
DEFAULT_SUITE_TARGETS: Final[frozenset[str]] = frozenset({"", ".", "tests", "test"})
DEFAULT_SUITE_LABEL: Final[str] = "__default_suite__"


def normalize_command_signature(command: tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    """Return a stable signature identifying *what a command attempts*.

    Two commands with the same signature are expected to produce the same result
    as long as the workspace is unchanged.
    """
    argv = [str(part) for part in (command or ())]
    if not argv:
        return ()

    # python3 -m pytest ... -> pytest ...
    if len(argv) >= 3 and argv[0] in PYTHON_LAUNCHERS and argv[1] == "-m":
        argv = argv[2:]

    program = argv[0]
    droppable = PRESENTATION_FLAGS.get(program, frozenset())
    droppable_with_value = PRESENTATION_VALUE_FLAGS.get(program, frozenset())

    targets: list[str] = []
    index = 1
    while index < len(argv):
        arg = argv[index]
        if arg in droppable_with_value:
            index += 2
            continue
        if arg in droppable:
            index += 1
            continue
        if arg.startswith(PRESENTATION_VALUE_PREFIXES):
            index += 1
            continue
        cleaned = _canonical_target(arg)
        if program in TEST_RUNNERS and cleaned in DEFAULT_SUITE_TARGETS:
            cleaned = DEFAULT_SUITE_LABEL
        targets.append(cleaned)
        index += 1

    if program in TEST_RUNNERS and not targets:
        targets = [DEFAULT_SUITE_LABEL]
    return (program, *sorted(targets))


def _canonical_target(arg: str) -> str:
    """Strip the ``./`` prefix and any trailing slashes from a path argument."""
    cleaned = arg
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned != "/":
        cleaned = cleaned.rstrip("/")
    return cleaned


def signature_is_self_consistent() -> list[dict[str, object]]:
    """Properties the signature must keep, for the invariant check in tests.

    A violation means two spellings of the same attempt would be counted
    separately (the bug this module exists to fix), or two genuinely different
    attempts would be merged (a false positive that would block real work).
    """
    violations: list[dict[str, object]] = []

    same_attempt = [
        ("pytest", "-q"),
        ("pytest", "tests/", "-q"),
        ("pytest",),
        ("pytest", ".", "-q"),
        ("python3", "-m", "pytest", "-q"),
        ("pytest", "-q", "--tb=short"),
        ("pytest", "tests", "--tb", "short"),
    ]
    signatures = {normalize_command_signature(item) for item in same_attempt}
    if len(signatures) != 1:
        violations.append({"kind": "same_attempt_not_collapsed", "signatures": sorted(str(s) for s in signatures)})

    distinct_attempts = [
        ("pytest", "tests/test_pricing.py"),
        ("pytest", "tests/test_order.py"),
        ("pytest", "-k", "pricing"),
        ("pytest", "-k", "order"),
        ("git", "diff"),
    ]
    if len({normalize_command_signature(item) for item in distinct_attempts}) != len(distinct_attempts):
        violations.append({"kind": "distinct_attempts_merged"})

    if normalize_command_signature(()) != ():
        violations.append({"kind": "empty_signature_not_empty"})
    return violations
