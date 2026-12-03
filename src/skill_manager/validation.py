"""Safe YAML parsing and the Skill validation extension point."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any

import yaml
from pydantic import ValidationError
from yaml.constructor import ConstructorError

from skill_manager.errors import SkillValidationError
from skill_manager.models import Skill

if TYPE_CHECKING:
    from skill_manager.requests import SkillYamlDocument


class SkillValidator(ABC):
    """Extension point for application-specific Skill policy.

    The Skill model already enforces schema, lifecycle and governance
    invariants. `SkillManager` runs the configured validator on every Skill
    it registers, generates or loads; it may normalize content but must keep
    the ID, revision, lifecycle, governance and origin.

    Example:
        ```python
        class RequireTags(SkillValidator):
            async def validate(self, skill):
                if not skill.metadata.tags:
                    raise SkillValidationError("every Skill needs at least one tag")
                return skill
        ```
    """

    @abstractmethod
    async def validate(self, skill: Skill) -> Skill:
        """Validate and return a possibly normalized Skill.

        Raises:
            SkillValidationError: If the Skill violates a rule.
        """


class _StrictLoader(yaml.SafeLoader):
    """A safe loader that rejects duplicate mapping keys at any depth."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        self.flatten_mapping(node)
        seen: set[Any] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            try:
                duplicate = key in seen
            except TypeError as error:
                raise ConstructorError(
                    None, None, "unhashable mapping key", key_node.start_mark
                ) from error
            if duplicate:
                raise ConstructorError(None, None, "duplicate mapping key", key_node.start_mark)
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def load_yaml_mapping(content: str) -> dict[str, Any]:
    """Parse one YAML mapping safely, rejecting duplicate keys at any depth.

    Raises:
        SkillValidationError: If the YAML is malformed, has duplicate keys or
            is not a mapping.
    """
    try:
        value: Any = yaml.load(content, Loader=_StrictLoader)  # noqa: S506 - a SafeLoader subclass
    except yaml.YAMLError as error:
        problem = getattr(error, "problem", None) or "syntax error"
        raise SkillValidationError(f"malformed Skill YAML: {problem}") from None
    if not isinstance(value, dict):
        raise SkillValidationError("a Skill YAML document must be a mapping")
    return value


def _summarize(error: ValidationError) -> str:
    problems = [
        f"{'.'.join(str(part) for part in item['loc']) or 'document'}: {item['msg']}"
        for item in error.errors(include_input=False, include_url=False)[:5]
    ]
    return "; ".join(problems)


def skill_from_mapping(value: dict[str, Any]) -> Skill:
    """Validate a persisted Skill mapping, which must carry an explicit ``skill_id``.

    Raises:
        SkillValidationError: If ``skill_id`` is missing or the mapping does not
            match Skill schema version 1.0; the message never echoes values.
    """
    if "skill_id" not in value:
        raise SkillValidationError("skill_id is required in persisted Skill YAML")
    try:
        return Skill.model_validate(value)
    except ValidationError as error:
        raise SkillValidationError(
            f"Skill YAML does not match Skill schema version 1.0: {_summarize(error)}"
        ) from None


async def parse_skill_yaml(document: SkillYamlDocument) -> Skill:
    """Parse one Skill YAML document without executing any of it.

    Parsing runs in a worker thread so large documents never block the event loop.

    Args:
        document: The YAML text and its size limit.

    Returns:
        The validated Skill; run a `SkillValidator` afterwards for policy checks.

    Raises:
        SkillValidationError: If the document is too large, malformed, has
            duplicate keys, lacks an explicit ``skill_id``, or does not match
            the Skill schema.
    """
    if len(document.content.encode()) > document.max_bytes:
        raise SkillValidationError(
            f"Skill YAML exceeds the {document.max_bytes}-byte document limit"
        )
    value = await asyncio.to_thread(load_yaml_mapping, document.content)
    return skill_from_mapping(value)


def dump_skill_yaml(skill: Skill) -> str:
    """Serialize a Skill to the canonical YAML document format."""
    return yaml.safe_dump(skill.model_dump(mode="json"), allow_unicode=True, sort_keys=True)


__all__ = ["SkillValidator", "dump_skill_yaml", "parse_skill_yaml"]
