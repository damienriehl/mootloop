"""Read-only containers for the JSON parsed into the journal cache."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Annotated, Any, TypeVar

from pydantic import AfterValidator, BeforeValidator, PlainSerializer, ValidationInfo

from mootloop.models.common import StrictModel

JOURNAL_SNAPSHOT = object()


class SnapshotModel(StrictModel, frozen=True):
    @property
    def model_fields_set(self) -> set[str]:
        # Clearing this set would change later dumps with exclude_unset=True.
        return super().model_fields_set.copy()


@dataclass(frozen=True, slots=True, eq=False)
class _FrozenObject(Mapping[str, Any]):
    _values: Mapping[str, Any]

    def __getitem__(self, key: str) -> Any:
        return self._values[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _FrozenObject):
            return self._values == other._values
        if isinstance(other, Mapping):
            return _thaw_object(self) == other
        return NotImplemented

    def __deepcopy__(self, memo: dict[int, Any]) -> dict[str, Any]:
        return _thaw_object(self)


def _freeze(value: Any) -> Any:
    if isinstance(value, dict):
        return _freeze_object(value)
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def _thaw(value: Any) -> Any:
    if isinstance(value, _FrozenObject):
        return _thaw_object(value)
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


def _thaw_object(value: _FrozenObject) -> dict[str, Any]:
    return {key: _thaw(item) for key, item in value.items()}


def _freeze_object(value: Mapping[str, Any]) -> _FrozenObject:
    return _FrozenObject(MappingProxyType({key: _freeze(item) for key, item in value.items()}))


def _snapshot_object(value: Mapping[str, Any], info: ValidationInfo) -> Mapping[str, Any]:
    return _freeze_object(value) if info.context is JOURNAL_SNAPSHOT else value


def _detach_object(value: Any) -> Any:
    return _thaw_object(value) if isinstance(value, _FrozenObject) else value


def snapshot_object_data(value: Mapping[str, Any]) -> dict[str, Any]:
    return _thaw_object(value) if isinstance(value, _FrozenObject) else dict(value)


SnapshotObject = Annotated[
    Mapping[str, Any],
    BeforeValidator(_detach_object),
    AfterValidator(_snapshot_object),
    PlainSerializer(snapshot_object_data),
]
_T = TypeVar("_T")
# An implicit runtime alias keeps Pydantic's array schema inline.
SnapshotSequence = Annotated[Sequence[_T], AfterValidator(tuple)]
