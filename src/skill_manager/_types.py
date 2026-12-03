"""Validated scalar types shared by the domain and request models."""

from __future__ import annotations

import re
import secrets
import time
from typing import Annotated
from urllib.parse import parse_qsl, urlsplit

from packaging.utils import canonicalize_version
from packaging.version import InvalidVersion, Version
from pydantic import AfterValidator

from skill_manager._frozen import is_secret_key

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_SKILL_ID = re.compile(r"sk_[0-7][0-9A-HJKMNP-TV-Z]{25}")
_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SOURCE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_MULTILINE_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_TIMESTAMP_MASK = (1 << 48) - 1
MAX_NAME_LENGTH = 64
"""Longest Skill name, matching the Agent Skills specification."""


def new_skill_id() -> str:
    """Return a new Skill ID: ``sk_`` plus a ULID (48-bit milliseconds, 80 random bits)."""
    value = ((time.time_ns() // 1_000_000) & _TIMESTAMP_MASK) << 80 | secrets.randbits(80)
    chars = []
    for _ in range(26):
        chars.append(_CROCKFORD[value & 31])
        value >>= 5
    return "sk_" + "".join(reversed(chars))


def _check_skill_id(value: str) -> str:
    if not _SKILL_ID.fullmatch(value):
        raise ValueError("Skill IDs are 'sk_' followed by a 26-character uppercase ULID")
    return value


def _check_name(value: str) -> str:
    if len(value) > MAX_NAME_LENGTH or not _NAME.fullmatch(value):
        raise ValueError(
            f"names are 1 to {MAX_NAME_LENGTH} lowercase letters and digits, in words joined"
            " by single hyphens"
        )
    return value


def _check_version(value: str) -> str:
    try:
        return str(Version(value))
    except InvalidVersion as error:
        raise ValueError("version must be a valid PEP 440 version") from error


def _check_source_id(value: str) -> str:
    if not _SOURCE_ID.fullmatch(value):
        raise ValueError(
            "source IDs are 1 to 128 letters, digits, '.', '_', ':' or '-',"
            " starting with a letter or digit"
        )
    return value


def version_key(version: str) -> str:
    """Return the canonical form of a PEP 440 version; equal versions share one key.

    ``1.0``, ``1.0.0`` and ``1.0.0.0`` all map to ``1``.
    """
    return canonicalize_version(version)


def _text(max_length: int, *, multiline: bool, allow_empty: bool = False) -> AfterValidator:
    control = _MULTILINE_CONTROL if multiline else _CONTROL

    def check(value: str) -> str:
        value = value.strip()
        if not value and not allow_empty:
            raise ValueError("value must not be blank")
        if len(value) > max_length:
            raise ValueError(f"value must be at most {max_length} characters")
        if control.search(value):
            raise ValueError("value must not contain control characters")
        return value

    return AfterValidator(check)


def _check_locator(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URLs must not embed credentials")
    if any(is_secret_key(key) for key, _ in parse_qsl(parsed.query, keep_blank_values=True)):
        raise ValueError("URLs must not carry credential query parameters")
    return value


SkillId = Annotated[str, AfterValidator(_check_skill_id)]
"""An immutable Skill ID: ``sk_`` followed by a 26-character ULID."""

SkillName = Annotated[str, AfterValidator(_check_name)]
"""A lowercase, hyphenated name of at most 64 characters, such as ``summarize-ticket``."""

SkillVersion = Annotated[str, AfterValidator(_check_version)]
"""A PEP 440 version, stored in its normalized form (``1.0.0-RC1`` becomes ``1.0.0rc1``)."""

SourceId = Annotated[str, AfterValidator(_check_source_id)]
"""A stable source identifier of 1 to 128 safe characters."""

Key = Annotated[str, _text(128, multiline=False)]
"""A stripped, single-line key of at most 128 characters."""

Label = Annotated[str, _text(256, multiline=False)]
"""A stripped, single-line label of at most 256 characters."""

Locator = Annotated[str, _text(2048, multiline=False), AfterValidator(_check_locator)]
"""A single-line location of at most 2048 characters, never carrying URL credentials."""

Paragraph = Annotated[str, _text(4000, multiline=True)]
"""Stripped text of at most 4000 characters; line breaks and tabs are allowed."""

Instruction = Annotated[str, _text(12_000, multiline=True)]
"""One stripped instruction of at most 12000 characters."""

Query = Annotated[str, _text(8000, multiline=True, allow_empty=True)]
"""A natural-language query of at most 8000 characters; may be blank."""


__all__ = [
    "MAX_NAME_LENGTH",
    "Instruction",
    "Key",
    "Label",
    "Locator",
    "Paragraph",
    "Query",
    "SkillId",
    "SkillName",
    "SkillVersion",
    "SourceId",
    "new_skill_id",
    "version_key",
]
