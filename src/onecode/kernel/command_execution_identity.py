"""Capture actual command dispatch environment without publishing its values."""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
from typing import Any, Iterator

_RECEIPT: ContextVar[dict[str, str] | None] = ContextVar('command_environment_receipt', default=None)


@contextmanager
def capture_command_environment() -> Iterator[dict[str, str]]:
    receipt: dict[str, str] = {}
    token = _RECEIPT.set(receipt)
    try:
        yield receipt
    except Exception as exc:
        try:
            setattr(exc, '_onecode_command_environment_id', receipt.get('environment_id', ''))
        except (AttributeError, TypeError):
            pass  # Preserve the original execution error even for immutable exceptions.
        raise
    finally:
        _RECEIPT.reset(token)


def record_command_environment(kind: str, inputs: dict[str, Any]) -> None:
    receipt = _RECEIPT.get()
    if receipt is not None:
        receipt['environment_id'] = kind + ':' + hashlib.sha256(
            json.dumps(inputs, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
