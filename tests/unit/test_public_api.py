from __future__ import annotations

import collections.abc
import inspect
from typing import Any

from pydantic import BaseModel
from refresh_engine import RefreshRequest

import skill_manager
from skill_manager import otel, postgres, requests, testing
from skill_manager.integrations import langchain
from skill_manager.models import FrozenModel

MODULES = (skill_manager, otel, postgres, testing, langchain)
# Hooks whose signatures are fixed by the upstream ABC they implement.
EXEMPT = {"aclose", "replace", "embed_documents", "embed_query", "record"}
NAMESPACE: dict[str, Any] = {
    **vars(collections.abc),
    **vars(skill_manager),
    **vars(requests),
    **vars(postgres),
    **vars(otel),
    **vars(langchain),
    "RefreshRequest": RefreshRequest,
}


def _accepted(annotation: Any) -> bool:
    if isinstance(annotation, str):
        annotation = eval(annotation, NAMESPACE)  # noqa: S307 - our own annotations
    return annotation is RefreshRequest or (
        isinstance(annotation, type) and issubclass(annotation, BaseModel)
    )


def _public_callables() -> list[tuple[str, Any]]:
    found: list[tuple[str, Any]] = []
    for module in MODULES:
        for name in module.__all__:
            value = getattr(module, name)
            if inspect.isfunction(value):
                found.append((name, value))
            elif inspect.isclass(value):
                for attribute, member in vars(value).items():
                    if (
                        attribute.startswith(("_", "model_"))
                        or attribute in EXEMPT
                        or not inspect.isfunction(member)
                    ):
                        continue
                    found.append((f"{name}.{attribute}", member))
    return found


def test_every_public_operation_takes_one_typed_request() -> None:
    checked = _public_callables()
    assert len(checked) > 40
    for label, function in checked:
        parameters = [
            parameter
            for parameter in inspect.signature(function).parameters.values()
            if parameter.name not in {"self", "cls"}
        ]
        assert len(parameters) <= 1, label
        for parameter in parameters:
            assert parameter.default is inspect.Parameter.empty, label
            assert parameter.kind is parameter.POSITIONAL_OR_KEYWORD, label
            assert _accepted(parameter.annotation), label


def test_constructors_take_one_config_object() -> None:
    for cls in (
        skill_manager.FilesystemSkillSource,
        skill_manager.RetrievalLoomDiscoveryProvider,
        postgres.PostgresSkillRegistry,
        postgres.PostgresSkillSource,
        otel.OpenTelemetrySkillObservabilitySink,
        langchain.LangChainEmbeddingModel,
        langchain.XStructuredSkillGenerator,
        skill_manager.SkillManager,
        skill_manager.InMemorySkillEvidence,
    ):
        parameters = list(inspect.signature(cls.__init__).parameters.values())[1:]
        assert len(parameters) == 1, cls
        assert _accepted(parameters[0].annotation.removesuffix(" | None")), cls


def test_removed_names_are_gone() -> None:
    for name in ("DefaultSkillValidator", "is_skill_id"):
        assert not hasattr(skill_manager, name)
        assert name not in skill_manager.__all__
    assert not hasattr(skill_manager.SkillManager, "list_pending_skills")
    assert issubclass(skill_manager.Skill, FrozenModel)
    assert all(hasattr(skill_manager, name) for name in skill_manager.__all__)
