"""Skill source contract and a safe filesystem implementation."""

from __future__ import annotations

import asyncio
import os
import stat
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, NamedTuple

from pydantic import BaseModel, ConfigDict, Field

from skill_manager._frozen import FREEZE, FrozenDict
from skill_manager._types import SourceId
from skill_manager.errors import SkillSourceError, SkillValidationError
from skill_manager.validation import dump_skill_yaml, load_yaml_mapping

if TYPE_CHECKING:
    from skill_manager.models import Skill
    from skill_manager.requests import SkillRef

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_BINARY = getattr(os, "O_BINARY", 0)
DEFAULT_MAX_DOCUMENTS = 100_000
"""Default cap on the documents one source may hold; a larger source fails to load."""


class SkillSourceSnapshot(BaseModel):
    """The result of one `SkillSource.load`.

    Attributes:
        documents: Locator to YAML text of every readable document.
        errors: Locator to a non-secret reason for every document that could
            not be read; one bad document never hides the others.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    documents: Annotated[Mapping[str, str], FREEZE] = Field(default_factory=FrozenDict)
    errors: Annotated[Mapping[str, str], FREEZE] = Field(default_factory=FrozenDict)


class SkillSource(ABC):
    """Where Skills originate; each source owns its own persistence.

    A source stores Skill YAML documents. `SkillManager` parses and validates
    them. Every implementation must keep these promises, which
    `skill_manager.testing.SkillSourceContract` verifies:

    - `load` returns every stored document keyed by a stable locator, and
      reports unreadable documents in `SkillSourceSnapshot.errors` instead of
      failing as a whole.
    - `save` atomically creates or replaces the document of ``skill.skill_id``,
      and the next `load` returns it exactly once.
    - `delete` removes the document and ignores unknown IDs; after a failed
      `delete` the source still knows the document.
    """

    @property
    @abstractmethod
    def source_id(self) -> str:
        """Return a stable, non-secret source identifier."""

    @abstractmethod
    async def load(self) -> SkillSourceSnapshot:
        """Return every document, without executing any of it.

        Raises:
            SkillSourceError: If the source as a whole cannot be read.
        """

    @abstractmethod
    async def save(self, skill: Skill) -> None:
        """Persist one validated Skill revision, replacing its previous document.

        Raises:
            SkillSourceError: If the document cannot be written.
        """

    @abstractmethod
    async def delete(self, ref: SkillRef) -> None:
        """Remove the document of a Skill; unknown IDs are ignored.

        Raises:
            SkillSourceError: If the document exists but cannot be removed.
        """

    async def aclose(self) -> None:  # noqa: B027 - optional hook with a no-op default
        """Release resources; the default does nothing."""


class FilesystemSkillSourceConfig(BaseModel):
    """The single input of `FilesystemSkillSource`.

    Attributes:
        root: Directory holding the Skill documents; created on first save.
        source_id: Stable identifier for this source.
        max_document_bytes: Largest file read; larger files are reported as
            errors without being read.
        max_documents: Most ``*.yaml`` and ``*.yml`` files the directory may hold.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    root: Path
    source_id: SourceId = "filesystem"
    max_document_bytes: int = Field(default=1_000_000, ge=1)
    max_documents: int = Field(default=DEFAULT_MAX_DOCUMENTS, ge=1)


class _Entry(NamedTuple):
    signature: tuple[int, int, int]
    skill_id: str | None


class FilesystemSkillSource(SkillSource):
    """Read and atomically write ``*.yaml`` and ``*.yml`` files in one directory.

    Symbolic links, non-regular files, oversized files and invalid UTF-8 are
    reported per document. Files are opened without following links and
    checked to be the file that was listed, so a swap between listing and
    reading is detected. New Skills are written to ``<skill_id>.yaml``; a
    Skill loaded from another file name is rewritten in place. Writes go to a
    temporary file that is flushed to disk and atomically renamed, so several
    processes may share a directory; concurrent writers of one Skill are
    ordered by the registry, not by the source.

    Args:
        config: The root directory, source identifier and limits.
    """

    def __init__(self, config: FilesystemSkillSourceConfig) -> None:
        self._root = config.root.expanduser().resolve()
        self._source_id = config.source_id
        self._max_bytes = config.max_document_bytes
        self._max_documents = config.max_documents
        self._paths: dict[str, Path] = {}
        self._entries: dict[str, _Entry] = {}

    @property
    def source_id(self) -> str:
        """Return the configured source identifier."""
        return self._source_id

    @property
    def root(self) -> Path:
        """Return the resolved source directory."""
        return self._root

    async def load(self) -> SkillSourceSnapshot:
        """Read every Skill document in the root directory."""
        try:
            snapshot, paths, entries = await asyncio.to_thread(self._load_sync)
        except OSError as error:
            raise SkillSourceError(
                f"cannot list filesystem Skill source {self.source_id!r}: {type(error).__name__}"
            ) from error
        self._paths, self._entries = paths, entries
        return snapshot

    def _load_sync(self) -> tuple[SkillSourceSnapshot, dict[str, Path], dict[str, _Entry]]:
        if not self._root.exists():
            return SkillSourceSnapshot(), {}, {}
        if not self._root.is_dir():
            raise SkillSourceError(f"Skill source {self.source_id!r} root is not a directory")
        with os.scandir(self._root) as listing:
            names = sorted(
                entry.name
                for entry in listing
                if entry.name.endswith((".yaml", ".yml")) and not entry.name.startswith(".")
            )
        if len(names) > self._max_documents:
            raise SkillSourceError(
                f"Skill source {self.source_id!r} holds more than {self._max_documents} documents"
            )
        documents: dict[str, str] = {}
        errors: dict[str, str] = {}
        paths: dict[str, Path] = {}
        entries: dict[str, _Entry] = {}
        for name in names:
            try:
                text, signature = self._read(self._root / name)
            except (OSError, SkillSourceError, UnicodeDecodeError) as error:
                errors[name] = _read_error(error)
                continue
            skill_id = self._skill_id(name, text, signature)
            entries[name] = _Entry(signature, skill_id)
            if skill_id is not None:
                if skill_id in paths:
                    errors[name] = f"duplicate skill_id, already defined in {paths[skill_id].name}"
                    continue
                paths[skill_id] = self._root / name
            documents[name] = text
        return SkillSourceSnapshot(documents=documents, errors=errors), paths, entries

    def _read(self, path: Path) -> tuple[str, tuple[int, int, int]]:
        listed = os.lstat(path)
        if stat.S_ISLNK(listed.st_mode):
            raise SkillSourceError("symbolic links are not allowed")
        if not stat.S_ISREG(listed.st_mode):
            raise SkillSourceError("not a regular file")
        if listed.st_size > self._max_bytes:
            raise SkillSourceError(f"exceeds the {self._max_bytes}-byte document limit")
        descriptor = os.open(path, os.O_RDONLY | _NOFOLLOW | _BINARY)
        with os.fdopen(descriptor, "rb") as handle:
            opened = os.fstat(handle.fileno())
            if (opened.st_dev, opened.st_ino) != (listed.st_dev, listed.st_ino):
                raise SkillSourceError("file changed while it was being read")
            data = handle.read(self._max_bytes + 1)
        if len(data) > self._max_bytes:
            raise SkillSourceError(f"exceeds the {self._max_bytes}-byte document limit")
        return data.decode("utf-8"), (opened.st_ino, opened.st_mtime_ns, opened.st_size)

    def _skill_id(self, name: str, text: str, signature: tuple[int, int, int]) -> str | None:
        cached = self._entries.get(name)
        if cached is not None and cached.signature == signature:
            return cached.skill_id
        try:
            value = load_yaml_mapping(text).get("skill_id")
        except SkillValidationError:
            return None
        return value if isinstance(value, str) else None

    async def save(self, skill: Skill) -> None:
        """Atomically and durably write the Skill document."""
        destination = self._paths.get(skill.skill_id, self._root / f"{skill.skill_id}.yaml")
        try:
            await asyncio.to_thread(self._save_sync, destination, dump_skill_yaml(skill))
        except OSError as error:
            raise SkillSourceError(
                f"cannot persist Skill {skill.skill_id!r}: {type(error).__name__}"
            ) from error
        self._paths[skill.skill_id] = destination

    def _save_sync(self, destination: Path, serialized: str) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        _refuse_link(destination)
        descriptor, name = tempfile.mkstemp(dir=self._root, prefix=".skill-", suffix=".tmp")
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(serialized.encode())
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
        _sync_directory(self._root)

    async def delete(self, ref: SkillRef) -> None:
        """Delete the Skill document, if present."""
        path = self._paths.get(ref.skill_id, self._root / f"{ref.skill_id}.yaml")
        try:
            await asyncio.to_thread(self._delete_sync, path)
        except OSError as error:
            raise SkillSourceError(
                f"cannot delete Skill {ref.skill_id!r}: {type(error).__name__}"
            ) from error
        self._paths.pop(ref.skill_id, None)

    def _delete_sync(self, path: Path) -> None:
        _refuse_link(path)
        try:
            path.unlink()
        except FileNotFoundError:
            return
        _sync_directory(self._root)


def _read_error(error: Exception) -> str:
    if isinstance(error, SkillSourceError):
        return str(error)
    if isinstance(error, UnicodeDecodeError):
        return "not valid UTF-8"
    return f"cannot read the document: {type(error).__name__}"


def _refuse_link(path: Path) -> None:
    if path.is_symlink():
        raise SkillSourceError(f"symbolic links are not allowed in Skill sources: {path.name}")


def _sync_directory(directory: Path) -> None:
    """Flush a rename or unlink to disk; Windows does not support syncing directories."""
    if os.name == "nt":
        return
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


__all__ = [
    "DEFAULT_MAX_DOCUMENTS",
    "FilesystemSkillSource",
    "FilesystemSkillSourceConfig",
    "SkillSource",
    "SkillSourceSnapshot",
]
