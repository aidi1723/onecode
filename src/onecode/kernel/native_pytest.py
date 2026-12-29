"""Isolated installed pytest with bounded selected-case completion evidence.

This observer rejects absent completion and ordinary printed summaries. It is
not a security boundary against arbitrary Python code in the same process.
"""
import json
import secrets
from typing import Sequence


PYTEST_GUARD = r'''
import json, os, sys
from pathlib import Path
token = sys.argv.pop(1)
emit = sys.__stderr__.write
dumps = json.dumps
root = Path.cwd().resolve()
os.environ['PYTEST_DISABLE_PLUGIN_AUTOLOAD'] = '1'
os.environ.pop('PYTEST_ADDOPTS', None)
os.environ.pop('PYTEST_PLUGINS', None)
sys.dont_write_bytecode = True
try:
    import pytest
    if Path(pytest.__file__).resolve().is_relative_to(root):
        raise ImportError('workspace pytest shadow is not an installed runner')
except ImportError:
    emit('Trusted installed pytest runner is unavailable.\n')
    sys.exit(2)
sys.path.insert(0, str(root))
selected, reports, collection_errors = [], {}, []
completed = False
observer_error = False
class Observer:
    def pytest_collection_finish(self, session):
        selected.extend(item.nodeid for item in session.items)
    def pytest_collectreport(self, report):
        if report.failed:
            collection_errors.append(report.nodeid)
    def pytest_runtest_logreport(self, report):
        global observer_error
        phases = reports.setdefault(report.nodeid, {})
        if report.when in phases:
            observer_error = True
        phases[report.when] = report.outcome
    def pytest_sessionfinish(self, session, exitstatus):
        global completed
        completed = True
observer = Observer()
tests_dir = (root / 'tests').resolve()
raw_args = list(sys.argv[1:])
def _targets_inside_tests(args):
    positional = []
    idx = 0
    while idx < len(args):
        val = args[idx]
        if val in {'-k', '-m'}:
            idx += 2
            continue
        if val.startswith('-'):
            idx += 1
            continue
        positional.append(val)
        idx += 1
    if not positional:
        return True
    for target in positional:
        node_path = target.split('::', 1)[0]
        try:
            resolved = (root / node_path).resolve()
        except OSError:
            return False
        if not resolved.is_relative_to(tests_dir):
            return False
    return True
allow_tests_conftest = (
    not (root / 'conftest.py').is_file()
    and tests_dir.is_dir()
    and any(p.is_file() for p in tests_dir.rglob('conftest.py'))
    and _targets_inside_tests(raw_args)
)
conftest_args = ['--confcutdir=' + str(tests_dir)] if allow_tests_conftest else ['--noconftest']
# Project config remains available for discovery; addopts and external plugins
# are disabled. Root conftest.py stays blocked; immutable tests/**/conftest.py
# is loaded only when scoped strictly inside tests/.
code = int(pytest.main([*conftest_args, '-o', 'addopts=', '-o', 'required_plugins=',
                        '-p', 'no:cacheprovider', *raw_args], plugins=[observer]))
coherent = completed and not observer_error and not collection_errors and len(selected) == len(set(selected))
coherent = coherent and set(selected) == set(reports)
passed = sum(set(phases) == {'setup', 'call', 'teardown'} and all(status == 'passed' for status in phases.values())
             for phases in reports.values())
skipped = sum('skipped' in phases.values() and 'failed' not in phases.values() for phases in reports.values())
failed = sum('failed' in phases.values() for phases in reports.values())
emit('ONECODE_PYTEST_COMPLETION=' + dumps({'token': token, 'completed': coherent,
    'selected': len(selected), 'passed': passed, 'skipped': skipped, 'failed': failed, 'exit_code': code}, sort_keys=True) + '\n')
sys.exit(code)
'''


def guarded_pytest_command(command: Sequence[str], args: list[str]) -> tuple[list[str], str]:
    token = secrets.token_hex(16)
    interpreter = command[0] if command[0] not in {'pytest', 'py.test'} else 'python3'
    return [interpreter, '-I', '-c', PYTEST_GUARD, token, *args], token


def pytest_completion_details(stdout: str, stderr: str, exit_code: int,
                              completion_token: str | None) -> tuple[int, int, int, int] | None:
    if completion_token is None:
        return None
    rows = [line.partition('=')[2] for line in (stdout + '\n' + stderr).splitlines()
            if line.startswith('ONECODE_PYTEST_COMPLETION=')]
    if len(rows) != 1:
        return None
    try:
        row = json.loads(rows[0])
    except ValueError:
        return None
    if (not isinstance(row, dict) or row.get('token') != completion_token or row.get('completed') is not True
            or type(row.get('exit_code')) is not int or row['exit_code'] != exit_code
            or any(type(row.get(key)) is not int or row[key] < 0 for key in ('selected', 'passed'))
            or row['passed'] > row['selected']):
        return None
    skipped = row.get('skipped', 0)
    failed = row.get('failed', 0)
    if type(skipped) is not int or skipped < 0 or type(failed) is not int or failed < 0:
        return None
    if row['passed'] + skipped + failed > row['selected']:
        return None
    return row['passed'], row['selected'], skipped, failed


def pytest_completion_counts(stdout: str, stderr: str, exit_code: int,
                             completion_token: str | None) -> tuple[int, int] | None:
    details = pytest_completion_details(stdout, stderr, exit_code, completion_token)
    if details is None:
        return None
    return details[0], details[1]
