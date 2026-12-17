"""No foreign error message reaches a caller, a log, an event or the evidence.

Injected components raise errors whose messages carry fake credentials. Every
representation a caller can obtain is checked: ``str``, ``repr``, ``args``,
``__cause__``, ``__context__``, exception-group members and the formatted
traceback, plus captured logs, observability events and AGXAI artifacts.
"""

from __future__ import annotations

import asyncio
import logging
import os
import traceback
from typing import TYPE_CHECKING

import pytest
from agxai import FailureMode, XAIConfig, XAIRuntime

from skill_manager import (
    FilesystemSkillSource,
    FilesystemSkillSourceConfig,
    InMemorySkillEvidence,
    LoadSkillRequest,
    RegisterSkillRequest,
    SkillConflictError,
    SkillManager,
    SkillManagerError,
    SkillManagerSetup,
    SkillQuery,
    SkillRef,
    SkillSourceError,
)
from skill_manager._redaction import _MAX_DEPTH, describe, public_error
from skill_manager.sources import SkillSource, SkillSourceSnapshot
from tests.helpers import FlakyRegistry, RecordingSink, make_skill

if TYPE_CHECKING:
    from pathlib import Path

    from skill_manager.sources import DeleteSkillDocumentRequest, SaveSkillDocumentRequest

SECRETS = (
    "postgresql://admin:super-secret@localhost/db",
    "sk-test-secret",
    "Bearer eyJhbGciOiJIUzI1NiJ9.secret-token",
    "x-api-key: api-key-secret",
)
LEAK = " | ".join(SECRETS)


def rendered(error: BaseException) -> str:
    """Return everything a caller can print about ``error``."""
    parts = ["".join(traceback.format_exception(error)), repr(error), repr(error.args)]
    seen: set[int] = set()
    pending: list[BaseException | None] = [error]
    while pending:
        item = pending.pop()
        if item is None or id(item) in seen:
            continue
        seen.add(id(item))
        parts += [str(item), repr(item), repr(item.args), repr(getattr(item, "__notes__", ()))]
        pending += [item.__cause__, item.__context__]
        if isinstance(item, BaseExceptionGroup):
            pending += list(item.exceptions)
    return "\n".join(parts)


def assert_clean(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text
    assert "super-secret" not in text


class LeakySource(SkillSource):
    """A custom source whose every failure quotes its credentials."""

    def __init__(self, failure: BaseException) -> None:
        self.failure = failure

    @property
    def source_id(self) -> str:
        return "leaky"

    async def load(self) -> SkillSourceSnapshot:
        raise self.failure

    async def read(self, ref: SkillRef) -> str | None:
        raise self.failure

    async def save(self, request: SaveSkillDocumentRequest) -> None:
        raise self.failure

    async def delete(self, request: DeleteSkillDocumentRequest) -> None:
        raise self.failure


def chained_failure() -> RuntimeError:
    """Return a foreign error whose message, cause and context all hold secrets."""
    try:
        try:
            raise KeyError(SECRETS[1])
        except KeyError as inner:
            raise ConnectionError(SECRETS[0]) from inner
    except ConnectionError:
        try:
            raise RuntimeError(LEAK)
        except RuntimeError as error:
            error.add_note(SECRETS[2])
            return error


async def test_foreign_errors_of_a_custom_source_are_withheld_everywhere(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    sink, plugin = RecordingSink(), InMemorySkillEvidence()
    runtime = XAIRuntime(XAIConfig(failure_mode=FailureMode.STRICT))
    runtime.plugins.add(plugin)
    manager = SkillManager(
        SkillManagerSetup(
            sources=(LeakySource(chained_failure()),), observability_sink=sink, xai_runtime=runtime
        )
    )
    async with manager:
        with pytest.raises(SkillManagerError) as caught:
            await manager.load(LoadSkillRequest(name_or_skill_id="missing"))
        with pytest.raises(SkillManagerError) as registered:
            await manager.register_skill(
                RegisterSkillRequest(skill=make_skill(), source_id="leaky")
            )
        errors = dict(manager.source_errors)
    for error in (caught.value, registered.value):
        text = rendered(error)
        assert_clean(text)
        assert error.__context__ is None or not isinstance(error.__context__, RuntimeError)
    assert "RuntimeError raised by an injected component or library" in rendered(registered.value)
    assert errors == {"leaky": "RuntimeError"}
    assert_clean(caplog.text)
    assert_clean(repr(sink.events))
    assert_clean(repr(plugin.artifacts))
    assert_clean(repr(runtime))


async def test_foreign_groups_are_rebuilt_with_scrubbed_members() -> None:
    registry = FlakyRegistry()
    group = ExceptionGroup(LEAK, [ValueError(SECRETS[0]), SkillConflictError(SECRETS[1])])
    registry.script.fail("put", group)
    async with SkillManager(SkillManagerSetup(registry=registry)) as manager:
        with pytest.raises(SkillManagerError) as caught:
            await manager.register_skill(RegisterSkillRequest(skill=make_skill()))
    assert_clean(rendered(caught.value))
    assert str(caught.value) == (
        "ExceptionGroup raised by an injected component or library; its message is withheld"
    )
    members = caught.value.__cause__
    assert isinstance(members, BaseExceptionGroup)
    # A package error class raised by injected code keeps only its category.
    assert [type(member) for member in members.exceptions] == [
        SkillManagerError,
        SkillConflictError,
    ]


async def test_a_cancellation_message_and_chain_are_scrubbed() -> None:
    registry = FlakyRegistry()
    async with SkillManager(SkillManagerSetup(registry=registry)) as manager:
        cancellation = asyncio.CancelledError(LEAK)
        cancellation.__context__ = RuntimeError(SECRETS[0])
        registry.script.fail("all", cancellation)
        with pytest.raises(asyncio.CancelledError) as caught:
            await manager.list_skills(SkillQuery())
    assert caught.value.args == ()
    assert_clean(rendered(caught.value))


async def test_adapter_errors_never_chain_the_raw_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied(path: object) -> object:
        raise PermissionError(13, "denied", SECRETS[0])

    monkeypatch.setattr(os, "scandir", denied)
    with pytest.raises(SkillSourceError, match="PermissionError") as caught:
        await FilesystemSkillSource(FilesystemSkillSourceConfig(root=tmp_path)).load()
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert_clean(rendered(caught.value))


def test_public_error_handles_cycles_depth_and_untrusted_package_classes() -> None:
    first, second = RuntimeError(SECRETS[0]), ValueError(SECRETS[1])
    first.__context__, second.__context__ = second, first
    assert_clean(rendered(public_error(first)))

    deep: BaseException = OSError(SECRETS[0])
    for _ in range(3 * _MAX_DEPTH):
        link = OSError(SECRETS[0])
        link.__cause__ = deep
        deep = link
    safe = public_error(deep)
    depth, current = 0, safe
    while current.__cause__ is not None:
        depth, current = depth + 1, current.__cause__
    assert depth <= _MAX_DEPTH + 1
    assert_clean(rendered(safe))

    # A package error class constructed by foreign code is not trusted.
    forged = SkillSourceError(SECRETS[0])
    assert describe(forged) == "SkillSourceError"
    assert type(public_error(forged)) is SkillSourceError
    assert_clean(rendered(public_error(forged)))
