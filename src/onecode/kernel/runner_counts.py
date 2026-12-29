"""Conservative selected-test counts for native runner summaries."""
import json
import re


def _parse_node_test_counts(text: str, exit_code: int) -> tuple[int, int] | None:
    rows = re.findall(r"^\s*(?:ℹ|#)\s+(tests|pass|fail|cancelled|skipped|todo)\s+(\d+)\s*$", text, re.MULTILINE)
    if not rows:
        return None
    labels: dict[str, int] = {}
    for label, count in rows:
        if label in labels:
            return None
        labels[label] = int(count)
    if not {"tests", "pass", "fail"}.issubset(labels):
        return None
    total = labels["tests"]
    passed = labels["pass"]
    failed = labels["fail"]
    cancelled = labels.get("cancelled", 0)
    skipped = labels.get("skipped", 0)
    todo = labels.get("todo", 0)
    if passed + failed + cancelled + skipped + todo != total:
        return None
    failed_eff = failed + cancelled
    if (exit_code == 0 and failed_eff > 0) or (exit_code != 0 and failed_eff == 0):
        return None
    return passed, total


def _parse_vitest_counts(text: str, exit_code: int) -> tuple[int, int] | None:
    summaries = re.findall(r'^\s*Tests\s+([^\n:]+?)\s*\((\d+)\)\s*$', text, re.MULTILINE)
    if len(summaries) != 1:
        return None
    body, total_str = summaries[0]
    total = int(total_str)
    entries = re.findall(r'(\d+)\s+(passed|failed|skipped|todo)', body)
    if not entries:
        return None
    labels = {label: int(count) for count, label in entries}
    if len(labels) != len(entries) or sum(labels.values()) != total:
        return None
    passed = labels.get('passed', 0)
    failed = labels.get('failed', 0)
    if (exit_code == 0 and failed > 0) or (exit_code != 0 and failed == 0):
        return None
    return passed, total


def _parse_mocha_counts(text: str, exit_code: int) -> tuple[int, int] | None:
    passing_rows = re.findall(r'^\s*(\d+)\s+passing\s*\([^)\n]+\)\s*$', text, re.MULTILINE)
    if len(passing_rows) != 1:
        return None
    failing_rows = re.findall(r'^\s*(\d+)\s+failing\s*$', text, re.MULTILINE)
    pending_rows = re.findall(r'^\s*(\d+)\s+pending\s*$', text, re.MULTILINE)
    if len(failing_rows) > 1 or len(pending_rows) > 1:
        return None
    passing = int(passing_rows[0])
    failing = int(failing_rows[0]) if failing_rows else 0
    pending = int(pending_rows[0]) if pending_rows else 0
    total = passing + failing + pending
    if (exit_code == 0 and failing > 0) or (exit_code != 0 and failing == 0):
        return None
    return passing, total


_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~])")
_GO_PKG_FOOTER_RE = re.compile(
    r"^(?:PASS\s*\n(?:coverage:[^\n]*\n)?ok|FAIL\s*\n(?:coverage:[^\n]*\n)?FAIL)\s+\S+\s+(?:\d+(?:\.\d+)?s|\(cached\))(?:\s+coverage:[^\n]*)?$"
    r"|^\?\s+\S+\s+\[no test files\]$",
    re.MULTILINE,
)
_GO_ROW_RE = re.compile(r"^--- (PASS|FAIL|SKIP): ([^\s]+)", re.MULTILINE)


def _strip_ansi(value: str) -> str:
    return _ANSI_ESCAPE_RE.sub("", value) if "\x1b" in value else value


def _parse_go_verbose_counts(text: str, exit_code: int) -> tuple[int, int] | None:
    """Parse `go test -v` per package block so duplicate names across packages do not collide."""
    cases: dict[tuple[str, str], str] = {}
    cursor = 0
    block_idx = 0
    matches = list(_GO_PKG_FOOTER_RE.finditer(text))
    if not matches:
        rows = _GO_ROW_RE.findall(text)
        block_cases = {("pkg-0", name): status.lower() for status, name in rows}
        if len(rows) != len(block_cases):
            return None
        cases = block_cases
    else:
        for match in matches:
            segment = text[cursor : match.start()]
            cursor = match.end()
            rows = _GO_ROW_RE.findall(segment)
            if not rows:
                continue
            pkg_key = f"pkg-{block_idx}"
            block_idx += 1
            seen_in_pkg: dict[tuple[str, str], str] = {}
            for status, name in rows:
                key = (pkg_key, name)
                if key in seen_in_pkg:
                    return None
                seen_in_pkg[key] = status.lower()
            cases.update(seen_in_pkg)
        tail_rows = _GO_ROW_RE.findall(text[cursor:])
        if tail_rows:
            pkg_key = f"pkg-{block_idx}"
            seen_in_pkg = {}
            for status, name in tail_rows:
                key = (pkg_key, name)
                if key in seen_in_pkg:
                    return None
                seen_in_pkg[key] = status.lower()
            cases.update(seen_in_pkg)
    if exit_code == 0 and re.search(
        r"^FAIL\s*\n(?:coverage:[^\n]*\n)?FAIL\s+\S+\s+(?:\d+(?:\.\d+)?s|\(cached\))\b",
        text,
        re.MULTILINE,
    ):
        return None
    if not cases:
        return None
    passed = sum(status == "pass" for status in cases.values())
    failed = sum(status == "fail" for status in cases.values())
    if (exit_code == 0 and failed) or (exit_code != 0 and not failed):
        return None
    return passed, len(cases)


def parse_native_test_counts(runner: str, stdout: str, stderr: str, exit_code: int) -> tuple[int, int] | None:
    text = _strip_ansi(stdout + '\n' + stderr)
    if runner == 'node':
        return _parse_node_test_counts(text, exit_code)
    if runner == 'cargo':
        rows = re.findall(r'^test result: (ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored;', text, re.MULTILINE)
        if not rows:
            return None
        if any((row[0] == 'ok') != (int(row[2]) == 0) for row in rows):
            return None
        passed = sum(int(row[1]) for row in rows)
        failed = sum(int(row[2]) for row in rows)
        total = passed + failed + sum(int(row[3]) for row in rows)
    elif runner == 'go':
        cases: dict[tuple[str, str], str] = {}
        running: set[tuple[str, str]] = set()
        packages: dict[str, str] = {}
        json_events = False
        for line in stdout.splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if not isinstance(item, dict) or 'Action' not in item:
                continue
            json_events = True
            package, test, action = str(item.get('Package', '')), item.get('Test'), item['Action']
            key = (package, str(test))
            if test and action == 'run':
                if key in running:
                    return None
                running.add(key)
            if action in {'pass', 'fail', 'skip'}:
                if test:
                    if key in cases:
                        return None
                    cases[key] = action
                else:
                    if package in packages:
                        return None
                    packages[package] = action
        if json_events:
            if set(cases) != running or any(package not in packages for package, _ in cases):
                return None
            if exit_code == 0 and any(value == 'fail' for value in packages.values()):
                return None
            if exit_code != 0 and not any(value == 'fail' for value in packages.values()):
                return None
            if not cases:
                return None
            passed = sum(status == 'pass' for status in cases.values())
            failed = sum(status == 'fail' for status in cases.values())
            total = len(cases)
        else:
            return _parse_go_verbose_counts(text, exit_code)
    elif runner == 'npm':
        summaries = re.findall(r'^Tests:\s*(.+)$', text, re.MULTILINE)
        if not summaries:
            return (
                _parse_node_test_counts(text, exit_code)
                or _parse_vitest_counts(text, exit_code)
                or _parse_mocha_counts(text, exit_code)
            )
        if len(summaries) != 1:
            return None
        entries = re.findall(r'(\d+)\s+(passed|failed|skipped|todo|total)', summaries[0])
        labels = {label: int(count) for count, label in entries}
        if len(labels) != len(entries):
            return None
        if 'total' not in labels or sum(labels.get(label, 0) for label in ('passed', 'failed', 'skipped', 'todo')) != labels['total']:
            return None
        passed, failed, total = labels.get('passed', 0), labels.get('failed', 0), labels['total']
    else:
        return None
    if exit_code == 0 and failed or exit_code != 0 and not failed:
        return None
    return passed, total
