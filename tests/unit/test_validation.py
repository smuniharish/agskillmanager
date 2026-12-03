from __future__ import annotations

import pytest

from skill_manager import (
    SkillValidationError,
    SkillYamlDocument,
    dump_skill_yaml,
    parse_skill_yaml,
)
from skill_manager.validation import load_yaml_mapping, skill_from_mapping
from tests.helpers import make_skill


async def test_round_trip() -> None:
    skill = make_skill(prompts={"system": "Résumé."})
    assert await parse_skill_yaml(SkillYamlDocument(content=dump_skill_yaml(skill))) == skill


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("a: 1\na: 2\n", "duplicate mapping key"),
        ("a:\n  b: 1\n  b: 2\n", "duplicate mapping key"),
        ("a:\n  - {c: 1, c: 2}\n", "duplicate mapping key"),
        ("? [1, 2]\n: x\n", "unhashable"),
        ("a: [\n", "malformed"),
        ("- 1\n", "must be a mapping"),
        ("!!python/object:os.system {}\n", "malformed"),
    ],
)
def test_yaml_is_parsed_strictly(content: str, message: str) -> None:
    with pytest.raises(SkillValidationError, match=message):
        load_yaml_mapping(content)


def test_merge_keys_are_supported() -> None:
    assert load_yaml_mapping("base: &b {x: 1}\nother:\n  <<: *b\n  y: 2\n")["other"] == {
        "x": 1,
        "y": 2,
    }


async def test_duplicate_skill_id_key_is_rejected() -> None:
    skill = make_skill()
    content = dump_skill_yaml(skill) + f"skill_id: {skill.skill_id}\n"
    with pytest.raises(SkillValidationError, match="duplicate"):
        await parse_skill_yaml(SkillYamlDocument(content=content))


async def test_size_limit() -> None:
    content = dump_skill_yaml(make_skill())
    with pytest.raises(SkillValidationError, match="byte document limit"):
        await parse_skill_yaml(SkillYamlDocument(content=content, max_bytes=10))


def test_skill_id_is_required_and_errors_hide_values() -> None:
    document = make_skill().model_dump(mode="json")
    with pytest.raises(SkillValidationError, match="skill_id is required"):
        skill_from_mapping({key: value for key, value in document.items() if key != "skill_id"})
    document["prompts"] = {"api_key": "hunter2-secret"}
    with pytest.raises(SkillValidationError, match=r"schema version 1\.0") as caught:
        skill_from_mapping(document)
    assert "hunter2-secret" not in str(caught.value)
