"""Read-only adaptation of measured revisions; observing is not causing.

No filesystem access, acceptance decisions, receipt writes or inferred final
rollback hashes belong here. Missing legacy measurements remain unknown.
"""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from onecode.kernel.path_identity import strip_relative_prefix
from onecode.kernel.terminal_observations import observed_mutation_paths


@dataclass(frozen=True)
class RevisionFact:
    path: str
    current_sha256: str | None
    invalidated_before_index: int
    cause_turn: int | None
    cause_index: int | None

    def permits(self, version: str | None, step_index: int) -> bool:
        return (step_index >= self.invalidated_before_index
                and (self.current_sha256 is None or version == self.current_sha256))


@dataclass(frozen=True)
class RevisionSnapshot:
    facts: tuple[RevisionFact, ...]

    def for_path(self, path: str) -> RevisionFact | None:
        path = strip_relative_prefix(path)
        return next((fact for fact in self.facts if fact.path == path), None)


def revision_snapshot(steps: Sequence[Any], current_versions: Mapping[str, str] | None) -> RevisionSnapshot:
    versions: dict[str, str] = {}
    boundaries: dict[str, int] = {}
    sources: dict[str, tuple[int, int]] = {}
    for index, step in enumerate(steps):
        for event in getattr(step.observation, 'read_events', ()):
            path, version = event.get('path'), event.get('content_sha256')
            if path and version:
                path = strip_relative_prefix(path)
                if versions.get(path) != version:
                    sources.pop(path, None)
                versions[path] = version
        changes = {strip_relative_prefix(path): change for path, change in
                   (getattr(step.observation, 'content_changes', None) or {}).items()}
        for path in observed_mutation_paths(step):
            boundaries[path] = index
            change = changes.get(path, {})
            if 'after_sha256' in change or 'post_sha256' in change:
                versions[path] = change.get('after_sha256', change.get('post_sha256')) or 'unavailable'
                sources[path] = index, step.turn_index
            else:
                versions.pop(path, None)
                sources.pop(path, None)
        rollback = (getattr(step, 'evidence', None) or {}).get('hard_gate_rollback')
        if isinstance(rollback, dict) and rollback.get('triggered'):
            for path in [*(rollback.get('restored_files') or ()), *(rollback.get('removed_files') or ())]:
                path = strip_relative_prefix(path)
                boundaries[path] = index
                versions.pop(path, None)
                sources.pop(path, None)
    for path, version in (current_versions or {}).items():
        path = strip_relative_prefix(path)
        if versions.get(path) != version:
            sources.pop(path, None)
        versions[path] = version
    return RevisionSnapshot(tuple(RevisionFact(
        path, versions.get(path), boundaries.get(path, -1),
        sources[path][1] if path in sources else None,
        sources[path][0] if path in sources else None,
    ) for path in sorted(versions.keys() | boundaries.keys())))
