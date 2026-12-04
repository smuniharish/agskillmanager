from __future__ import annotations

import asyncio
import multiprocessing
import os
import stat
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

import pytest
from filelock import FileLock
from refresh_engine import RefreshRequest

from skill_manager import (
    DeleteSkillDocumentRequest,
    FilesystemSkillSource,
    FilesystemSkillSourceConfig,
    RegisterSkillRequest,
    RemoveSkillRequest,
    SaveSkillDocumentRequest,
    Skill,
    SkillConflictError,
    SkillManager,
    SkillManagerError,
    SkillManagerSetup,
    SkillQuery,
    SkillRef,
    SkillSourceError,
    SkillYamlDocument,
    SourceLimits,
    dump_skill_yaml,
    parse_skill_yaml,
)
from skill_manager import sources as sources_module
from skill_manager.sources import LOCK_FILE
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

    async def make_source(self, limits: SourceLimits) -> SkillSource:
        return filesystem(self.root, **limits.model_dump())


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


def save(skill: Skill, expected: Skill | None = None) -> SaveSkillDocumentRequest:
    return SaveSkillDocumentRequest(
        skill_id=skill.skill_id,
        document=dump_skill_yaml(skill),
        expected=None if expected is None else dump_skill_yaml(expected),
    )


def delete(skill: Skill) -> DeleteSkillDocumentRequest:
    return DeleteSkillDocumentRequest(skill_id=skill.skill_id, expected=dump_skill_yaml(skill))


async def test_skill_ids_are_cached_by_file_signature(tmp_path: Path) -> None:
    skill = make_skill()
    path = tmp_path / "custom.yaml"
    path.write_text(dump_skill_yaml(skill), encoding="utf-8", newline="")
    source = filesystem(tmp_path)
    await source.load()
    assert (await source.load()).documents == {"custom.yaml": dump_skill_yaml(skill)}
    path.write_text("a: [\n", encoding="utf-8", newline="")
    assert (await source.load()).documents == {"custom.yaml": "a: [\n"}
    await source.save(save(skill))
    assert sorted(item.name for item in tmp_path.iterdir()) == [
        LOCK_FILE,
        "custom.yaml",
        f"{skill.skill_id}.yaml",
    ]


async def test_save_rewrites_in_place_atomically_and_delete_is_conditional(
    tmp_path: Path,
) -> None:
    skill = make_skill()
    (tmp_path / "custom.yaml").write_text(dump_skill_yaml(skill), encoding="utf-8", newline="")
    source = filesystem(tmp_path)
    await source.load()
    changed = skill.replace(revision=2, instructions=("Changed.",))
    await source.save(save(changed, skill))
    assert sorted(item.name for item in tmp_path.iterdir()) == [LOCK_FILE, "custom.yaml"]
    assert (tmp_path / "custom.yaml").read_text(encoding="utf-8") == dump_skill_yaml(changed)
    with pytest.raises(SkillConflictError, match="changed concurrently"):
        await source.delete(delete(skill))
    await source.delete(delete(changed))
    await source.delete(delete(changed))
    assert [item.name for item in tmp_path.iterdir()] == [LOCK_FILE]
    other = make_skill("other")
    await source.save(save(other))
    assert await source.read(SkillRef(skill_id=other.skill_id)) == dump_skill_yaml(other)
    assert sorted(item.name for item in tmp_path.iterdir()) == [
        LOCK_FILE,
        f"{other.skill_id}.yaml",
    ]


async def test_a_document_created_by_another_process_is_found(tmp_path: Path) -> None:
    skill = make_skill()
    first, second = filesystem(tmp_path), filesystem(tmp_path)
    assert await first.read(SkillRef(skill_id=skill.skill_id)) is None
    await first.load()
    await second.save(save(skill))
    with pytest.raises(SkillConflictError):
        await first.save(save(skill.replace(revision=2, instructions=("Stale.",))))
    assert await first.read(SkillRef(skill_id=skill.skill_id)) == dump_skill_yaml(skill)


async def test_documents_that_are_not_utf8_are_refused(tmp_path: Path) -> None:
    skill = make_skill()
    (tmp_path / f"{skill.skill_id}.yaml").write_bytes(b"name: \xff\xfe")
    with pytest.raises(SkillSourceError, match="not valid UTF-8"):
        await filesystem(tmp_path).save(save(skill))


async def test_failed_write_before_rename_keeps_the_previous_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skill = make_skill()
    source = filesystem(tmp_path)
    await source.save(save(skill))

    def broken_fsync(descriptor: int) -> None:
        raise OSError(5, "disk failure")

    monkeypatch.setattr(os, "fsync", broken_fsync)
    with pytest.raises(SkillSourceError, match=r"cannot persist .*OSError"):
        await source.save(save(skill.replace(revision=2, instructions=("Changed.",)), skill))
    assert sorted(item.name for item in tmp_path.iterdir()) == [
        LOCK_FILE,
        f"{skill.skill_id}.yaml",
    ]
    assert (tmp_path / f"{skill.skill_id}.yaml").read_text(encoding="utf-8") == dump_skill_yaml(
        skill
    )


async def test_failed_directory_sync_leaves_exactly_the_requested_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skill = make_skill()
    changed = skill.replace(revision=2, instructions=("Changed.",))
    source = filesystem(tmp_path)
    await source.save(save(skill))

    def broken_sync(directory: Path) -> None:
        raise OSError(5, "disk failure")

    monkeypatch.setattr(sources_module, "_sync_directory", broken_sync)
    with pytest.raises(SkillSourceError, match=r"cannot persist .*OSError"):
        await source.save(save(changed, skill))
    ref = SkillRef(skill_id=skill.skill_id)
    assert await source.read(ref) == dump_skill_yaml(changed)
    # The write is visible, so restoring it is the caller's conditional save.
    monkeypatch.undo()
    await source.save(save(skill, changed))
    monkeypatch.setattr(sources_module, "_sync_directory", broken_sync)
    with pytest.raises(SkillSourceError, match=r"cannot delete .*OSError"):
        await source.delete(delete(skill))
    assert await source.read(ref) is None


async def test_link_destinations_and_delete_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skill = make_skill()
    source = filesystem(tmp_path)
    await source.save(save(skill))

    def unlink(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError(13, "denied")

    monkeypatch.setattr(Path, "unlink", unlink)
    with pytest.raises(SkillSourceError, match=r"cannot delete .*PermissionError"):
        await source.delete(delete(skill))
    changed = skill.replace(revision=2, instructions=("Changed.",))
    monkeypatch.setattr(Path, "is_symlink", lambda self: True)
    with pytest.raises(SkillSourceError, match="symbolic links"):
        await source.save(save(changed, skill))
    with pytest.raises(SkillSourceError, match="symbolic links"):
        await source.delete(delete(skill))
    assert await source.read(SkillRef(skill_id=skill.skill_id)) == dump_skill_yaml(skill)


async def test_writes_wait_for_the_directory_lock(tmp_path: Path) -> None:
    source = filesystem(tmp_path)
    blocked = FilesystemSkillSource(FilesystemSkillSourceConfig(root=tmp_path, lock_timeout=0.05))
    await source.save(save(make_skill()))
    with (
        FileLock(tmp_path / LOCK_FILE),
        pytest.raises(SkillSourceError, match=r"lock was not acquired within 0\.05s"),
    ):
        await blocked.save(save(make_skill("other")))
    assert len((await source.load()).documents) == 1


async def test_reads_of_a_missing_root_create_nothing(tmp_path: Path) -> None:
    source = filesystem(tmp_path / "absent")
    skill = make_skill()
    assert await source.read(SkillRef(skill_id=skill.skill_id)) is None
    await source.delete(delete(skill))
    assert not (tmp_path / "absent").exists()


def _race(root: str, document: str, expected: str | None, skill_id: str, limit: int) -> str:
    source = FilesystemSkillSource(
        FilesystemSkillSourceConfig(root=Path(root), max_documents=limit)
    )
    request = SaveSkillDocumentRequest(skill_id=skill_id, document=document, expected=expected)
    try:
        asyncio.run(source.save(request))
    except SkillManagerError as error:
        return type(error).__name__
    return "saved"


@pytest.fixture
def plain_main(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep spawned workers from re-running a ``__main__`` another test left behind."""
    monkeypatch.setitem(sys.modules, "__main__", ModuleType("__main__"))


def _in_processes(*calls: tuple[Any, ...]) -> list[str]:
    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=len(calls), mp_context=context) as pool:
        return list(pool.map(_race, *zip(*calls, strict=True)))


@pytest.mark.usefixtures("plain_main")
async def test_processes_sharing_a_directory_have_one_winner(tmp_path: Path) -> None:
    base = make_skill()
    await filesystem(tmp_path).save(save(base))
    expected = dump_skill_yaml(base)
    updates = [base.replace(revision=2, instructions=(f"Process {i}.",)) for i in range(4)]
    outcomes = await asyncio.to_thread(
        _in_processes,
        *((str(tmp_path), dump_skill_yaml(u), expected, base.skill_id, 10) for u in updates),
    )
    assert sorted(outcomes) == ["SkillConflictError"] * 3 + ["saved"]
    stored = await filesystem(tmp_path).read(SkillRef(skill_id=base.skill_id))
    assert stored == dump_skill_yaml(updates[outcomes.index("saved")])


@pytest.mark.usefixtures("plain_main")
async def test_processes_creating_documents_respect_capacity(tmp_path: Path) -> None:
    skills = [make_skill(f"skill-{index}") for index in range(4)]
    outcomes = await asyncio.to_thread(
        _in_processes,
        *((str(tmp_path), dump_skill_yaml(s), None, s.skill_id, 2) for s in skills),
    )
    assert sorted(outcomes) == ["SkillSourceLimitError"] * 2 + ["saved"] * 2
    assert len((await filesystem(tmp_path).load()).documents) == 2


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


async def test_a_fresh_source_finds_a_custom_filename_without_load(tmp_path: Path) -> None:
    skill = make_skill()
    custom = tmp_path / "custom.yaml"
    custom.write_text(dump_skill_yaml(skill), encoding="utf-8", newline="")
    ref = SkillRef(skill_id=skill.skill_id)
    assert await filesystem(tmp_path).read(ref) == dump_skill_yaml(skill)
    # Creating it again is a no-op or a conflict; never a second document.
    await filesystem(tmp_path).save(save(skill))
    with pytest.raises(SkillConflictError):
        await filesystem(tmp_path).save(save(skill.replace(instructions=("Other.",))))
    assert sorted(item.name for item in tmp_path.iterdir()) == [LOCK_FILE, "custom.yaml"]
    changed = skill.replace(revision=2, instructions=("Changed.",))
    await filesystem(tmp_path).save(save(changed, skill))
    assert sorted(item.name for item in tmp_path.iterdir()) == [LOCK_FILE, "custom.yaml"]
    assert custom.read_text(encoding="utf-8") == dump_skill_yaml(changed)
    await filesystem(tmp_path).delete(delete(changed))
    assert [item.name for item in tmp_path.iterdir()] == [LOCK_FILE]


async def test_a_skill_defined_by_several_documents_is_refused(tmp_path: Path) -> None:
    skill = make_skill()
    for name in ("one.yaml", "two.yaml"):
        (tmp_path / name).write_text(dump_skill_yaml(skill), encoding="utf-8", newline="")
    (tmp_path / "broken.yaml").write_bytes(b"\xff\xfe")
    source = filesystem(tmp_path)
    with pytest.raises(SkillConflictError, match=r"one\.yaml, two\.yaml"):
        await source.read(SkillRef(skill_id=skill.skill_id))
    changed = skill.replace(revision=2, instructions=("Changed.",))
    with pytest.raises(SkillConflictError, match="several documents"):
        await source.save(save(changed, skill))
    with pytest.raises(SkillConflictError, match="several documents"):
        await source.delete(delete(skill))
    assert (tmp_path / "one.yaml").read_text(encoding="utf-8") == dump_skill_yaml(skill)


async def test_a_duplicate_added_after_load_is_detected_by_every_operation(
    tmp_path: Path,
) -> None:
    skill = make_skill()
    ref = SkillRef(skill_id=skill.skill_id)
    (tmp_path / "custom.yaml").write_text(dump_skill_yaml(skill), encoding="utf-8", newline="")
    source = filesystem(tmp_path)
    assert set((await source.load()).documents) == {"custom.yaml"}
    # A cached read must not hide a second document that appears later.
    assert await source.read(ref) == dump_skill_yaml(skill)
    (tmp_path / "zcopy.yaml").write_text(dump_skill_yaml(skill), encoding="utf-8", newline="")
    changed = skill.replace(revision=2, instructions=("Changed.",))
    for operation in (
        source.read(ref),
        source.save(save(changed, skill)),
        source.delete(delete(skill)),
    ):
        with pytest.raises(SkillConflictError, match=r"custom\.yaml, zcopy\.yaml"):
            await operation
    assert (await source.load()).errors == {
        "zcopy.yaml": "duplicate skill_id, already defined in custom.yaml"
    }
    for name in ("custom.yaml", "zcopy.yaml"):
        assert (tmp_path / name).read_text(encoding="utf-8") == dump_skill_yaml(skill)

    (tmp_path / "custom.yaml").unlink()
    assert await source.read(ref) == dump_skill_yaml(skill)
    await source.save(save(changed, skill))
    assert sorted(item.name for item in tmp_path.iterdir()) == [LOCK_FILE, "zcopy.yaml"]
    await source.delete(delete(changed))
    assert (await source.load()).documents == {}
    assert await source.read(ref) is None


async def test_concurrent_operations_never_act_on_an_ambiguous_skill(tmp_path: Path) -> None:
    skill = make_skill()
    for name in ("a.yaml", "b.yaml"):
        (tmp_path / name).write_text(dump_skill_yaml(skill), encoding="utf-8", newline="")
    sources = [filesystem(tmp_path) for _ in range(4)]
    changed = skill.replace(revision=2, instructions=("Changed.",))
    outcomes = await asyncio.gather(
        *(
            operation
            for source in sources
            for operation in (source.save(save(changed, skill)), source.delete(delete(skill)))
        ),
        return_exceptions=True,
    )
    assert all(isinstance(outcome, SkillConflictError) for outcome in outcomes)
    for name in ("a.yaml", "b.yaml"):
        assert (tmp_path / name).read_text(encoding="utf-8") == dump_skill_yaml(skill)


async def test_a_known_document_that_becomes_unreadable_fails_closed(tmp_path: Path) -> None:
    skill = make_skill()
    custom = tmp_path / "custom.yaml"
    custom.write_text(dump_skill_yaml(skill), encoding="utf-8", newline="")
    (tmp_path / "unrelated.yaml").write_bytes(b"\xff")
    source = filesystem(tmp_path)
    assert await source.read(SkillRef(skill_id=skill.skill_id)) == dump_skill_yaml(skill)
    custom.write_bytes(b"\xff\xfe")
    # Writing <skill_id>.yaml now would leave two documents once custom.yaml is repaired.
    with pytest.raises(SkillSourceError, match="not valid UTF-8"):
        await source.save(save(skill))
    with pytest.raises(SkillSourceError, match="not valid UTF-8"):
        await source.delete(delete(skill))
    assert sorted(item.name for item in tmp_path.iterdir()) == [
        LOCK_FILE,
        "custom.yaml",
        "unrelated.yaml",
    ]


async def test_a_default_filename_holding_another_document_is_not_overwritten(
    tmp_path: Path,
) -> None:
    skill, other = make_skill(), make_skill("other")
    taken = tmp_path / f"{skill.skill_id}.yaml"
    taken.write_text(dump_skill_yaml(other), encoding="utf-8", newline="")
    source = filesystem(tmp_path)
    assert await source.read(SkillRef(skill_id=skill.skill_id)) is None
    with pytest.raises(SkillConflictError, match="holds another document"):
        await source.save(save(skill))
    assert taken.read_text(encoding="utf-8") == dump_skill_yaml(other)


async def test_a_root_that_is_a_file_is_an_invalid_source(tmp_path: Path) -> None:
    root = tmp_path / "file"
    root.write_text("x", encoding="utf-8", newline="")
    source, skill = filesystem(root), make_skill()
    for operation in (
        source.read(SkillRef(skill_id=skill.skill_id)),
        source.save(save(skill)),
        source.delete(delete(skill)),
    ):
        with pytest.raises(SkillSourceError, match="not a directory"):
            await operation
    assert root.read_text(encoding="utf-8") == "x"


async def test_documents_removed_during_a_lookup_are_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skill, other = make_skill(), make_skill("other")
    gone = tmp_path / "gone.yaml"
    gone.write_text(dump_skill_yaml(other), encoding="utf-8", newline="")
    source = filesystem(tmp_path)
    await source.load()
    real_lstat = os.lstat

    def lstat(path: Any) -> os.stat_result:
        if Path(path) == gone:
            raise FileNotFoundError(path)
        return real_lstat(path)

    monkeypatch.setattr(sources_module.os, "lstat", lstat)
    assert await source.read(SkillRef(skill_id=skill.skill_id)) is None


@pytest.mark.usefixtures("plain_main")
async def test_processes_updating_a_custom_filename_have_one_winner(tmp_path: Path) -> None:
    base = make_skill()
    (tmp_path / "custom.yaml").write_text(dump_skill_yaml(base), encoding="utf-8", newline="")
    expected = dump_skill_yaml(base)
    updates = [base.replace(revision=2, instructions=(f"Process {i}.",)) for i in range(3)]
    outcomes = await asyncio.to_thread(
        _in_processes,
        *((str(tmp_path), dump_skill_yaml(u), expected, base.skill_id, 10) for u in updates),
    )
    assert sorted(outcomes) == ["SkillConflictError"] * 2 + ["saved"]
    assert sorted(item.name for item in tmp_path.iterdir()) == [LOCK_FILE, "custom.yaml"]
    assert (tmp_path / "custom.yaml").read_text(encoding="utf-8") == dump_skill_yaml(
        updates[outcomes.index("saved")]
    )


async def test_a_removal_blocked_by_a_duplicate_is_not_undone_by_refresh(tmp_path: Path) -> None:
    source = FilesystemSkillSource(FilesystemSkillSourceConfig(root=tmp_path))
    async with SkillManager(SkillManagerSetup(sources=(source,))) as manager:
        skill = await manager.register_skill(RegisterSkillRequest(skill=make_skill()))
        original = tmp_path / f"{skill.skill_id}.yaml"
        duplicate = tmp_path / "copy.yaml"
        duplicate.write_bytes(original.read_bytes())
        with pytest.raises(SkillConflictError, match="several documents"):
            await manager.remove_skill(RemoveSkillRequest(skill_id=skill.skill_id))
        # Nothing was removed: the catalog and both documents are unchanged.
        assert original.exists()
        assert await manager.list_skills(SkillQuery()) == (skill,)

        duplicate.unlink()
        await manager.remove_skill(RemoveSkillRequest(skill_id=skill.skill_id))
        await manager.refresh(RefreshRequest())
        assert await manager.list_skills(SkillQuery()) == ()
        assert not any(tmp_path.glob("*.yaml"))


async def test_a_document_deleted_while_scanning_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = FilesystemSkillSource(FilesystemSkillSourceConfig(root=tmp_path))
    skill = make_skill()
    await source.save(save(skill))
    listed = source._names
    monkeypatch.setattr(source, "_names", lambda: [*listed(), "vanished.yaml"])
    assert await source.read(SkillRef(skill_id=skill.skill_id)) == dump_skill_yaml(skill)
