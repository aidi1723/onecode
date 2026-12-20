"""Immutable prompt content and request evidence, independent of session I/O.

Blocks own every serialized byte. A reference may replace duplicate metadata
only when its complete mandatory block survives in this final plan. Frozen body
evidence distinguishes the existing admission metric from transport encoding;
it is not proof that a transport sent those bytes (that integration is P4).
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import json
from typing import Any

from onecode.kernel.model_provider import PreparedModelRequest


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class ContextBlock:
    key: str
    level: int
    text: str
    reference: str | None = None

    def __post_init__(self) -> None:
        if not self.key or type(self.level) is not int or self.level not in range(4):
            raise ValueError('context block requires an identity and Context-L0..L3 level')


@dataclass(frozen=True)
class ViewPlan:
    state_revision: str
    policy_version: str
    blocks: tuple[ContextBlock, ...]
    read_capacity: int = 15500
    visible: tuple[tuple[str, str, frozenset[int]], ...] = ()
    source_slots: tuple[tuple[int, str], ...] = ()
    rule_keys: tuple[str, ...] = ()
    stage: str = 'full'
    omissions: tuple[tuple[str, str, frozenset[int]], ...] = ()
    source_origins: tuple[tuple[str, str, str, frozenset[int]], ...] = ()
    context_evidence_json: str = ''

    def __post_init__(self) -> None:
        if type(self.read_capacity) is not int or self.read_capacity < 0:
            raise ValueError('view capacity must be a nonnegative integer')
        unique: dict[str, ContextBlock] = {}
        for block in self.blocks:
            if block.key in unique and unique[block.key] != block:
                raise ValueError(f'conflicting context identity: {block.key}')
            unique.setdefault(block.key, block)
        for block in unique.values():
            if block.reference is not None:
                target = unique.get(block.reference)
                if target is None or target.level != 0 or target.reference is not None or target is block:
                    raise ValueError(f'context reference lacks a complete mandatory target: {block.reference}')
        object.__setattr__(self, 'blocks', tuple(unique.values()))
        object.__setattr__(self, 'visible', tuple((p, v, frozenset(lines)) for p, v, lines in self.visible))
        object.__setattr__(self, 'omissions', tuple((p, v, frozenset(lines)) for p, v, lines in self.omissions))
        object.__setattr__(self, 'source_slots', tuple(self.source_slots))
        object.__setattr__(self, 'rule_keys', tuple(self.rule_keys))
        object.__setattr__(self, 'source_origins', tuple((p, v, origin, frozenset(lines))
                                                      for p, v, origin, lines in self.source_origins))

    def serialize(self, separator: str = '\n') -> str:
        return separator.join(block.text for block in self.blocks)

    @property
    def prompt_sha256(self) -> str:
        return _digest(self.serialize().encode('utf-8'))

    @property
    def plan_sha256(self) -> str:
        record = {
            'state_revision': self.state_revision, 'policy_version': self.policy_version,
            'blocks': [(b.key, b.level, b.text, b.reference) for b in self.blocks],
            'visible': [(p, v, sorted(lines)) for p, v, lines in self.visible],
            'omissions': [(p, v, sorted(lines)) for p, v, lines in self.omissions],
            'source_slots': self.source_slots, 'rule_keys': self.rule_keys,
            'read_capacity': self.read_capacity, 'stage': self.stage,
            'source_origins': [(p, v, origin, sorted(lines)) for p, v, origin, lines in self.source_origins],
            'context_evidence_json': self.context_evidence_json,
        }
        return _digest(json.dumps(record, sort_keys=True, ensure_ascii=False).encode('utf-8'))

    def with_output_allowance(self, requested: int, actual: int, focus_shortfall: int = 0,
                              *, explicit_cap: bool = True) -> ViewPlan:
        values = (requested, actual, focus_shortfall)
        if any(type(value) is not int or value < 0 or value >= 10**12 for value in values):
            raise ValueError('output allowance must fit the fixed 12-digit policy slot')
        if actual > requested:
            raise ValueError('actual output allowance cannot exceed requested allowance')
        block = ContextBlock('resource_output', 0,
            f"Output allowance: mode={'cap    ' if explicit_cap else 'reserve'}; "
            f'requested={requested:012d}; actual={actual:012d}; '
            f'shortfall={requested - actual:012d}; focus_capacity_shortfall={focus_shortfall:012d}.')
        existing = tuple(item for item in self.blocks if item.key != block.key)
        return replace(self, blocks=(*existing, block))


@dataclass(frozen=True)
class PreparedTurn:
    """Owned immutable bytes; callers receive fresh mutable legacy adapter bodies."""
    state_revision: str
    policy_version: str
    prompt: str
    endpoint: str
    timeout_seconds: float
    admission_body_bytes: bytes
    wire_body_bytes: bytes
    prompt_sha256: str
    plan_sha256: str
    body_sha256: str
    requested_output_tokens: int
    actual_output_tokens: int
    explicit_output_cap: bool

    @classmethod
    def freeze(cls, view: ViewPlan, request: PreparedModelRequest, *, admission_body: dict[str, Any],
               requested_output_tokens: int, actual_output_tokens: int) -> PreparedTurn:
        prompt = view.serialize()
        if request.prompt != prompt:
            raise ValueError('prepared request prompt does not match the ViewPlan')
        canonical = json.dumps(admission_body, ensure_ascii=False).encode('utf-8')
        wire = json.dumps(request.body).encode('utf-8')
        return cls(view.state_revision, view.policy_version, prompt, request.endpoint,
                   request.timeout_seconds, canonical, wire, view.prompt_sha256, view.plan_sha256,
                   _digest(wire), requested_output_tokens, actual_output_tokens,
                   any(key in request.body for key in ('max_output_tokens', 'max_completion_tokens', 'max_tokens')))

    def as_model_request(self) -> PreparedModelRequest:
        return PreparedModelRequest(
            self.prompt,
            self.endpoint,
            json.loads(self.wire_body_bytes),
            self.timeout_seconds,
            wire_body_bytes=self.wire_body_bytes,
            body_sha256=self.body_sha256,
            admission_body_bytes=self.admission_body_bytes,
        )

