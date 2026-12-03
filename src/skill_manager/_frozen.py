"""Deeply immutable mappings, bounded JSON values and credential-key detection."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Annotated, Any, NoReturn

from pydantic import AfterValidator, BeforeValidator, JsonValue, PlainSerializer

MAX_DEPTH = 32
"""Deepest accepted nesting of a JSON value; deeper values are rejected, never truncated."""

_SECRET_KEY = re.compile(
    r"secret|passw(?:or)?d|token(?!s|count|limit|usage|budget)|credential|apikey|accesskey|privatekey|authorization"
    r"|cookie|sessionid|connectionstring"
)
_SEPARATORS = re.compile(r"[^a-z0-9]")


class FrozenDict[K, V](dict[K, V]):
    """A ``dict`` that refuses mutation, so validated state cannot change afterwards.

    It stays a ``dict`` for serialization and downstream validation, and it can
    be pickled and copied.
    """

    __slots__ = ()

    def _immutable(self, *_: object, **__: object) -> NoReturn:
        raise TypeError("this mapping is immutable")

    __setitem__ = __delitem__ = __ior__ = _immutable
    clear = pop = popitem = setdefault = update = _immutable

    def __reduce__(self) -> tuple[type[FrozenDict[K, V]], tuple[dict[K, V]]]:
        return type(self), (dict(self),)

    def __copy__(self) -> FrozenDict[K, V]:
        return self

    def __deepcopy__(self, memo: dict[int, object]) -> FrozenDict[K, V]:
        return self


def is_secret_key(key: str) -> bool:
    """Return whether a key names a credential, ignoring case and separators.

    ``api_key``, ``API-Key``, ``apiKey`` and ``x-api-key`` all match.
    """
    return _SECRET_KEY.search(_SEPARATORS.sub("", key.casefold())) is not None


def thaw(value: Any) -> Any:
    """Return ``value`` with mappings as ``dict`` and sequences as ``list``.

    Raises:
        ValueError: If the value nests deeper than `MAX_DEPTH` or contains a cycle.
    """
    return _thaw(value, 0, set())


def _thaw(value: Any, depth: int, path: set[int]) -> Any:
    if not isinstance(value, (Mapping, list, tuple)):
        return value
    if depth >= MAX_DEPTH:
        raise ValueError(f"value nests deeper than {MAX_DEPTH} levels")
    marker = id(value)
    if marker in path:
        raise ValueError("value must not contain reference cycles")
    path.add(marker)
    try:
        if isinstance(value, Mapping):
            return {key: _thaw(item, depth + 1, path) for key, item in value.items()}
        return [_thaw(item, depth + 1, path) for item in value]
    finally:
        path.discard(marker)


def freeze(value: Any) -> Any:
    """Return an acyclic JSON value with mappings as `FrozenDict` and sequences as tuples."""
    if isinstance(value, Mapping):
        return FrozenDict({key: freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze(item) for item in value)
    return value


def reject_secret_keys(value: Any) -> Any:
    """Return an acyclic value unchanged, or raise if any key at any depth names a credential.

    Raises:
        ValueError: If a key is credential-like; the value itself is never echoed.
    """
    if isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(key, str) and is_secret_key(key):
                raise ValueError("credential-like keys are not allowed")
            reject_secret_keys(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            reject_secret_keys(item)
    return value


def _reject_secret_mapping_keys(value: Mapping[str, Any]) -> Mapping[str, Any]:
    if any(is_secret_key(key) for key in value):
        raise ValueError("credential-like keys are not allowed")
    return value


FREEZE = AfterValidator(FrozenDict)
"""Store a validated mapping as a `FrozenDict`."""

NO_SECRET_KEYS = AfterValidator(_reject_secret_mapping_keys)
"""Reject a mapping whose top-level keys name credentials."""

FrozenJson = Annotated[
    Mapping[str, JsonValue],
    BeforeValidator(thaw),
    AfterValidator(freeze),
    PlainSerializer(thaw, return_type=dict[str, JsonValue]),
]
"""An acyclic, deeply immutable JSON object nested at most `MAX_DEPTH` levels."""

SafeJson = Annotated[FrozenJson, AfterValidator(reject_secret_keys)]
"""A `FrozenJson` object without credential-like keys at any depth."""


__all__ = [
    "FREEZE",
    "MAX_DEPTH",
    "NO_SECRET_KEYS",
    "FrozenDict",
    "FrozenJson",
    "SafeJson",
    "freeze",
    "is_secret_key",
    "reject_secret_keys",
    "thaw",
]
