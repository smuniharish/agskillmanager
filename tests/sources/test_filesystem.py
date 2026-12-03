from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from skill_manager import (
    FilesystemSkillSource,
    FilesystemSkillSourceConfig,
    SkillRef,
    SkillSourceError,
    SkillYamlDocument,
    dump_skill_yaml,
    parse_skill_yaml,
)
from skill_manager import sources as sources_module
from skill_manager.testing import SkillSourceContract
from tests.helpers import make_skill

if TYPE_CHECKING:
    from skill_manager.sources import SkillSource


def filesystem(root: Path, source_id: str = "filesystem", **limits: int) -> FilesystemSkillSource:
    return FilesystemSkillSource(
        FilesystemSkillSourceConfig(root=root, source_id=source_id, **limits)
    )


class TestFilesystemSkillSource(SkillSourceContract):
    @pytest.fixture(autouse=True)
    def _root(self, tmp_path: Path) -> None:
        self.root = tmp_path / "skills"

    async def make_source(self) -> SkillSource:
        return filesystem(self.root)


async def test_missing_root_loads_nothing_and_root_is_resolved(tmp_path: Path) -> None:
    source = filesystem(tmp_path / "absent", "docs")
    snapshot = await source.load()
    assert (snapshot.documents, snapshot.errors) == ({}, {})
    assert source.root == (tmp_path / "absent").resolve()
    assert source.source_id == "docs"


async def test_root_must_be_a_readable_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = tmp_path / "file"
    file.write_text("x", encoding="utf-8", newline="")
    with pytest.raises(SkillSourceError, match="not a directory"):
        await filesystem(file).load()

    def denied(path: Any) -> Any:
        raise PermissionError(13, "denied", "secret-path")

    monkeypatch.setattr(os, "scandir", denied)
    with pytest.raises(SkillSourceError, match=r"cannot list .*PermissionError") as caught:
        await filesystem(tmp_path).load()
    assert "secret-path" not in str(caught.value)


async def test_max_documents_counts_only_visible_yaml(tmp_path: Path) -> None:
    for name in ("a.yaml", "b.yml", ".hidden.yaml", "notes.txt"):
        (tmp_path / name).write_text("x: 1\n", encoding="utf-8", newline="")
    assert set((await filesystem(tmp_path, max_documents=2).load()).documents) == {
        "a.yaml",
        "b.yml",
    }
    with pytest.raises(SkillSourceError, match="more than 1 documents"):
        await filesystem(tmp_path, max_documents=1).load()


async def test_bad_documents_are_isolated(tmp_path: Path) -> None:
    good, other = make_skill("good"), make_skill("other")
    (tmp_path / "good.yaml").write_text(dump_skill_yaml(good), encoding="utf-8", newline="")
    (tmp_path / "zcopy.yaml").write_text(dump_skill_yaml(good), encoding="utf-8", newline="")
    (tmp_path / "other.yml").write_text(dump_skill_yaml(other), encoding="utf-8", newline="")
    (tmp_path / "broken.yaml").write_text("a: [\n", encoding="utf-8", newline="")
    (tmp_path / "number.yaml").write_text("skill_id: 5\n", encoding="utf-8", newline="")
    (tmp_path / "binary.yaml").write_bytes(b"\xff\xfe\x00")
    (tmp_path / "large.yaml").write_text("x" * 5000, encoding="utf-8", newline="")
    (tmp_path / "folder.yaml").mkdir()

    snapshot = await filesystem(tmp_path, max_document_bytes=4000).load()

    assert set(snapshot.documents) == {"broken.yaml", "good.yaml", "number.yaml", "other.yml"}
    assert snapshot.errors == {
        "binary.yaml": "not valid UTF-8",
        "folder.yaml": "not a regular file",
        "large.yaml": "exceeds the 4000-byte document limit",
        "zcopy.yaml": "duplicate skill_id, already defined in good.yaml",
    }
    assert await parse_skill_yaml(SkillYamlDocument(content=snapshot.documents["good.yaml"])) == (
        good
    )


async def test_documents_that_change_while_read_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "grows.yaml").write_text("x" * 50, encoding="utf-8", newline="")
    (tmp_path / "swapped.yaml").write_text("x: 1\n", encoding="utf-8", newline="")
    real = os.lstat

    def lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        result = real(path, *args, **kwargs)
        fields = list(result[:10])
        if Path(path).name == "grows.yaml":
            fields[6] = 1
        elif Path(path).name == "swapped.yaml":
            fields[1] += 1
        return os.stat_result(fields)

    monkeypatch.setattr(os, "lstat", lstat)
    errors = (await filesystem(tmp_path, max_document_bytes=10).load()).errors
    assert errors == {
        "grows.yaml": "exceeds the 10-byte document limit",
        "swapped.yaml": "file changed while it was being read",
    }


async def test_symbolic_links_and_unreadable_files_are_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "link.yaml").write_text("x: 1\n", encoding="utf-8", newline="")
    (tmp_path / "locked.yaml").write_text("x: 1\n", encoding="utf-8", newline="")
    real_lstat, real_open = os.lstat, os.open

    def lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        result = real_lstat(path, *args, **kwargs)
        if Path(path).name != "link.yaml":
            return result
        fields = list(result[:10])
        fields[0] = stat.S_IFLNK | 0o777
        return os.stat_result(fields)

    def open_(path: Any, *args: Any, **kwargs: Any) -> int:
        if Path(path).name == "locked.yaml":
            raise PermissionError(13, "denied")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)
    monkeypatch.setattr(os, "open", open_)
    assert (await filesystem(tmp_path).load()).errors == {
        "link.yaml": "symbolic links are not allowed",
        "locked.yaml": "cannot read the document: PermissionError",
    }


async def test_real_symbolic_links_are_rejected(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_text(dump_skill_yaml(make_skill()), encoding="utf-8", newline="")
    try:
        (tmp_path / "link.yaml").symlink_to(target)
    except OSError:
        pytest.skip("symbolic links are not available")
    source = filesystem(tmp_path)
    assert (await source.load()).errors == {"link.yaml": "symbolic links are not allowed"}


async def test_skill_ids_are_cached_by_file_signature(tmp_path: Path) -> None:
    skill = make_skill()
    path = tmp_path / "custom.yaml"
    path.write_text(dump_skill_yaml(skill), encoding="utf-8", newline="")
    source = filesystem(tmp_path)
    await source.load()
    assert (await source.load()).documents == {"custom.yaml": dump_skill_yaml(skill)}
    path.write_text("a: [\n", encoding="utf-8", newline="")
    assert (await source.load()).documents == {"custom.yaml": "a: [\n"}
    await source.save(skill)
    assert sorted(item.name for item in tmp_path.iterdir()) == [
        "custom.yaml",
        f"{skill.skill_id}.yaml",
    ]


async def test_save_rewrites_in_place_atomically_and_delete_takes_a_ref(tmp_path: Path) -> None:
    skill = make_skill()
    (tmp_path / "custom.yaml").write_text(dump_skill_yaml(skill), encoding="utf-8", newline="")
    source = filesystem(tmp_path)
    await source.load()
    changed = skill.replace(revision=2, instructions=("Changed.",))
    await source.save(changed)
    assert [item.name for item in tmp_path.iterdir()] == ["custom.yaml"]
    assert (tmp_path / "custom.yaml").read_text(encoding="utf-8") == dump_skill_yaml(changed)
    await source.delete(SkillRef(skill_id=skill.skill_id))
    assert list(tmp_path.iterdir()) == []
    await source.delete(SkillRef(skill_id=skill.skill_id))
    other = make_skill("other")
    await source.save(other)
    assert [item.name for item in tmp_path.iterdir()] == [f"{other.skill_id}.yaml"]


async def test_failed_save_keeps_the_previous_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skill = make_skill()
    source = filesystem(tmp_path)
    await source.save(skill)

    def broken_fsync(descriptor: int) -> None:
        raise OSError(5, "disk failure")

    monkeypatch.setattr(os, "fsync", broken_fsync)
    with pytest.raises(SkillSourceError, match=r"cannot persist .*OSError"):
        await source.save(skill.replace(revision=2, instructions=("Changed.",)))
    assert [item.name for item in tmp_path.iterdir()] == [f"{skill.skill_id}.yaml"]
    assert (tmp_path / f"{skill.skill_id}.yaml").read_text(encoding="utf-8") == dump_skill_yaml(
        skill
    )


async def test_link_destinations_and_delete_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skill = make_skill()
    source = filesystem(tmp_path)
    await source.save(skill)

    def unlink(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError(13, "denied")

    monkeypatch.setattr(Path, "unlink", unlink)
    with pytest.raises(SkillSourceError, match=r"cannot delete .*PermissionError"):
        await source.delete(SkillRef(skill_id=skill.skill_id))
    monkeypatch.setattr(Path, "is_symlink", lambda self: True)
    with pytest.raises(SkillSourceError, match="symbolic links"):
        await source.save(skill)
    with pytest.raises(SkillSourceError, match="symbolic links"):
        await source.delete(SkillRef(skill_id=skill.skill_id))


def test_directories_are_synced_on_posix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(os, "open", lambda path, flags: calls.append("open") or 7)
    monkeypatch.setattr(os, "fsync", lambda descriptor: calls.append(f"fsync {descriptor}"))
    monkeypatch.setattr(os, "close", lambda descriptor: calls.append(f"close {descriptor}"))
    sources_module._sync_directory(tmp_path)
    assert calls == ["open", "fsync 7", "close 7"]


def test_directories_are_not_synced_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(os, "open", lambda path, flags: pytest.fail("opened a directory"))
    sources_module._sync_directory(tmp_path)
