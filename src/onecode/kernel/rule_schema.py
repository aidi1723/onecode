"""Canonical 3-bit plane and 6-bit execution state schema helpers."""
from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType


RULE_SCHEMA_V1 = "onecode-state-v1"
RULE_SCHEMA_V2 = "onecode-state-v2"
NEUTRAL_RULE_SCHEMA = "onecode-state-v2"
ACTIVE_RULE_SCHEMA = RULE_SCHEMA_V2

LEGACY_PLANES: Mapping[str, int] = MappingProxyType(
    {
        "p000": 0b000,
        "p001": 0b001,
        "p010": 0b010,
        "p011": 0b011,
        "p100": 0b100,
        "p101": 0b101,
        "p110": 0b110,
        "p111": 0b111,
    }
)

CANONICAL_PLANES: Mapping[str, int] = MappingProxyType(
    {
        "p000": 0b000,
        "p001": 0b001,
        "p010": 0b010,
        "p011": 0b011,
        "p100": 0b100,
        "p101": 0b101,
        "p110": 0b110,
        "p111": 0b111,
    }
)

CANONICAL_BIT_PATTERNS: Mapping[str, tuple[int, int, int]] = MappingProxyType(
    {
        "p000": (0, 0, 0),
        "p001": (1, 0, 0),
        "p010": (0, 1, 0),
        "p011": (1, 1, 0),
        "p100": (0, 0, 1),
        "p101": (1, 0, 1),
        "p110": (0, 1, 1),
        "p111": (1, 1, 1),
    }
)

CANONICAL_COMPLEMENT_PAIRS = (
    ("p000", "p111"),
    ("p001", "p110"),
    ("p010", "p101"),
    ("p011", "p100"),
)


def plane_table(schema: str) -> Mapping[str, int]:
    if schema == RULE_SCHEMA_V1:
        return LEGACY_PLANES
    if schema in {RULE_SCHEMA_V2, NEUTRAL_RULE_SCHEMA}:
        return CANONICAL_PLANES
    raise ValueError(f"unknown rule schema: {schema!r}")


def normalize_rule_schema(schema: object) -> str:
    """Resolve a recorded schema while treating untagged records as v1."""
    if schema is None:
        return RULE_SCHEMA_V1
    if not isinstance(schema, str):
        raise ValueError(f"rule schema must be a string: {schema!r}")
    plane_table(schema)
    return schema


def validate_plane_bits(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0b111:
        raise ValueError(f"plane value must be an integer between 0 and 7: {value!r}")
    return value


def validate_status(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0b111111:
        raise ValueError(f"status must be an integer between 0 and 63: {value!r}")
    return value


def convert_plane_bits(value: int, source_schema: str, target_schema: str) -> int:
    source = plane_table(source_schema)
    target = plane_table(target_schema)
    name_by_value = {bits: name for name, bits in source.items()}
    return target[name_by_value[validate_plane_bits(value)]]


def convert_status(value: int, source_schema: str, target_schema: str) -> int:
    status = validate_status(value)
    inner = convert_plane_bits(status & 0b111, source_schema, target_schema)
    outer = convert_plane_bits((status >> 3) & 0b111, source_schema, target_schema)
    return (outer << 3) | inner


def canonical_encoding_certificate() -> dict[str, object]:
    invalid_bit_patterns = []
    for name, expected_bits in CANONICAL_BIT_PATTERNS.items():
        bits = CANONICAL_PLANES[name]
        actual_bits = tuple((bits >> bit_index) & 1 for bit_index in range(3))
        if actual_bits != expected_bits:
            invalid_bit_patterns.append(
                {
                    "name": name,
                    "bits": bits,
                    "expected_bits": list(expected_bits),
                    "actual_bits": list(actual_bits),
                }
            )

    invalid_complement_pairs = []
    for left_name, right_name in CANONICAL_COMPLEMENT_PAIRS:
        complement = CANONICAL_PLANES[left_name] ^ 0b111
        if complement != CANONICAL_PLANES[right_name]:
            invalid_complement_pairs.append(
                {
                    "left": left_name,
                    "right": right_name,
                    "actual": complement,
                    "expected": CANONICAL_PLANES[right_name],
                }
            )

    return {
        "schema": RULE_SCHEMA_V2,
        "plane_count": len(CANONICAL_PLANES),
        "complement_pairs": [list(pair) for pair in CANONICAL_COMPLEMENT_PAIRS],
        "invalid_bit_patterns": invalid_bit_patterns,
        "invalid_complement_pairs": invalid_complement_pairs,
        "valid": not invalid_bit_patterns and not invalid_complement_pairs,
    }
