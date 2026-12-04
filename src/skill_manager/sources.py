"""Skill source contract and a safe filesystem implementation."""

from __future__ import annotations

import asyncio
import os
import stat
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, NamedTuple

from filelock import FileLock, Timeout
from pydantic import BaseModel, ConfigDict, Field

from skill_manager._frozen import FREEZE, FrozenDict
from skill_manager._types import SkillId, SourceId
from skill_manager.errors import (
    SkillConflictError,
    SkillSourceError,
    SkillSourceLimitError,
    SkillValidationError,
)
from skill_manager.validation import load_yaml_mapping

if TYPE_CHECKING:
    from skill_manager.requests import SkillRef

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_BINARY = getattr(os, "O_BINARY", 0)
LOCK_FILE = ".agskillmanager.lock"
"""Name of the lock file `FilesystemSkillSource` creates in its root directory."""
DEFAULT_MAX_DOCUMENTS = 100_000
"""Default cap on the documents one source may hold."""
DEFAULT_MAX_DOCUMENT_BYTES = 1_000_000
"""Default cap on the UTF-8 size of one document."""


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


class _SourceRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class StoredSkillDocument(_SourceRequest):
    """The document a source holds for one Skill, read under the source's write lock.

    Attributes:
        content: The stored YAML text, or None when the Skill has no document.
    """

    content: str | None = None


class SaveSkillDocumentRequest(_SourceRequest):
    """Input of `SkillSource.save`: a compare-and-swap of one Skill document.

    Attributes:
        skill_id: The Skill the document belongs to.
        document: The complete new YAML document.
        expected: The exact document the caller decided against, or None when
            the Skill must not have a document yet.
    """

    skill_id: SkillId
    document: Annotated[str, Field(min_length=1)]
    expected: str | None

    @property
    def size(self) -> int:
        """Return the UTF-8 size of ``document`` in bytes."""
        return len(self.document.encode())

    def plan(self, stored: StoredSkillDocument) -> bool:
        """Decide the write against the stored document, read under the source's lock.

        Returns:
            True when the document must be written; False when the stored
            document already is ``document``, so a retried save changes nothing.

        Raises:
            SkillConflictError: If the stored document is not the expected one.
        """
        if stored.content == self.document:
            return False
        if stored.content != self.expected:
            raise SkillConflictError(
                f"the document of Skill {self.skill_id!r} changed concurrently;"
                " reload the source and retry"
            )
        return True


class DeleteSkillDocumentRequest(_SourceRequest):
    """Input of `SkillSource.delete`: a compare-and-delete of one Skill document.

    Attributes:
        skill_id: The Skill whose document is deleted.
        expected: The exact document the caller decided against.
    """

    skill_id: SkillId
    expected: str

    def plan(self, stored: StoredSkillDocument) -> bool:
        """Decide the delete against the stored document, read under the source's lock.

        Returns:
            True when the document must be deleted; False when it is already
            gone, so a retried delete changes nothing.

        Raises:
            SkillConflictError: If the stored document is not the expected one.
        """
        if stored.content is None:
            return False
        if stored.content != self.expected:
            raise SkillConflictError(
                f"the document of Skill {self.skill_id!r} changed concurrently;"
                " reload the source and retry"
            )
        return True


class SkillSource(ABC):
    """Where Skills originate; each source owns its own persistence.

    A source stores Skill YAML documents. `SkillManager` serializes, parses
    and validates them. Every implementation must keep these promises, which
    `skill_manager.testing.SkillSourceContract` verifies:

    - `load` returns every stored document keyed by a stable locator, and
      reports unreadable documents in `SkillSourceSnapshot.errors` instead of
      failing as a whole.
    - `read` returns the stored document of one Skill ID, read from storage
      rather than from a cache.
    - `save` and `delete` are conditional: they compare the stored document
      with the request's expected document and change it only if it
      matches, using a lock or transaction shared by every writer of the same
      storage, including other processes. Repeating an applied request
      succeeds without change.
    - A write is all-or-nothing: if `save` or `delete` raises, the stored
      document is either unchanged or exactly the requested result.
    - Limits are enforced before writing: an oversized document, or a new
      document beyond the document limit, raises `SkillSourceLimitError`
      without changing the source. Rewriting an existing document is allowed
      when the source is full.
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
    async def read(self, ref: SkillRef) -> str | None:
        """Return the stored document of ``ref.skill_id``, or None if there is none.

        Raises:
            SkillSourceError: If the document exists but cannot be read.
        """

    @abstractmethod
    async def save(self, request: SaveSkillDocumentRequest) -> None:
        """Create or replace one document if the stored one is the expected one.

        Raises:
            SkillConflictError: If the stored document is not the expected one.
            SkillSourceLimitError: If the write would exceed a source limit.
            SkillSourceError: If the document cannot be written.
        """

    @abstractmethod
    async def delete(self, request: DeleteSkillDocumentRequest) -> None:
        """Remove one document if it is the expected one; a missing document is ignored.

        Raises:
            SkillConflictError: If the stored document is not the expected one.
            SkillSourceError: If the document exists but cannot be removed.
        """

    async def aclose(self) -> None:  # noqa: B027 - optional hook with a no-op default
        """Release resources; the default does nothing."""


class SourceCapacityCheck(_SourceRequest):
    """Input of `SourceLimits.check_capacity`.

    Attributes:
        skill_id: The Skill whose new document would be added.
        stored_documents: Documents the source holds, counted under its write lock.
    """

    skill_id: SkillId
    stored_documents: int = Field(ge=0)


class SourceLimits(_SourceRequest):
    """Limits a source enforces before every write, and while loading.

    Attributes:
        max_documents: Most documents the source may hold.
        max_document_bytes: Largest UTF-8 size of one document.
    """

    max_documents: int = Field(default=DEFAULT_MAX_DOCUMENTS, ge=1)
    max_document_bytes: int = Field(default=DEFAULT_MAX_DOCUMENT_BYTES, ge=1)

    def check_size(self, request: SaveSkillDocumentRequest) -> None:
        """Raise `SkillSourceLimitError` if the request's document is too large."""
        if request.size > self.max_document_bytes:
            raise SkillSourceLimitError(
                f"the document of Skill {request.skill_id!r} is {request.size} bytes,"
                f" above the {self.max_document_bytes}-byte document limit"
            )

    def check_capacity(self, request: SourceCapacityCheck) -> None:
        """Raise `SkillSourceLimitError` if adding a document would exceed ``max_documents``."""
        if request.stored_documents >= self.max_documents:
            raise SkillSourceLimitError(
                f"cannot add Skill {request.skill_id!r}: the source already holds"
                f" its limit of {self.max_documents} documents"
            )


class FilesystemSkillSourceConfig(BaseModel):
    """The single input of `FilesystemSkillSource`.

    Attributes:
        root: Directory holding the Skill documents; created on first save.
        source_id: Stable identifier for this source.
        max_document_bytes: Largest document read or written.
        max_documents: Most ``*.yaml`` and ``*.yml`` files the directory may hold.
        lock_timeout: Seconds to wait for the directory lock before failing.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    root: Path
    source_id: SourceId = "filesystem"
    max_document_bytes: int = Field(default=DEFAULT_MAX_DOCUMENT_BYTES, ge=1)
    max_documents: int = Field(default=DEFAULT_MAX_DOCUMENTS, ge=1)
    lock_timeout: float = Field(default=30.0, gt=0, le=3600)


class _Entry(NamedTuple):
    signature: tuple[int, int, int]
    skill_id: str | None


class FilesystemSkillSource(SkillSource):
    """Read and atomically write ``*.yaml`` and ``*.yml`` files in one directory.

    Symbolic links, non-regular files, oversized files and invalid UTF-8 are
    reported per document. Files are opened without following links and
    checked to be the file that was listed, so a swap between listing and
    reading is detected.

    Every load, read and write holds an exclusive lock on
    ``<root>/.agskillmanager.lock`` (see `LOCK_FILE`), so managers in several
    processes, or on several hosts sharing a filesystem with working
    ``flock``/``LockFileEx`` semantics, can share one directory. Writes go to
    a temporary file that is flushed to disk and atomically renamed, so a
    document is never torn. Programs that edit the directory without the lock
    are not coordinated; their changes are detected as conflicts only when
    they change a document a manager is about to write.

    New Skills are written to ``<skill_id>.yaml``; a Skill loaded from another
    file name is rewritten in place.

    Args:
        config: The root directory, source identifier, limits and lock timeout.
    """

    def __init__(self, config: FilesystemSkillSourceConfig) -> None:
        self._root = config.root.expanduser().resolve()
        self._source_id = config.source_id
        self._limits = SourceLimits(
            max_documents=config.max_documents, max_document_bytes=config.max_document_bytes
        )
        self._lock_timeout = config.lock_timeout
        self._lock = FileLock(
            self._root / LOCK_FILE, timeout=config.lock_timeout, preserve_lock_file=True
        )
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
        snapshot, paths, entries = await self._run(
            self._load_sync, f"cannot list filesystem Skill source {self.source_id!r}"
        )
        self._paths, self._entries = paths, entries
        return snapshot

    async def read(self, ref: SkillRef) -> str | None:
        """Return the document of ``ref.skill_id``, or None if there is none."""
        path, text = await self._run(
            lambda: self._locked_current(ref.skill_id), f"cannot read Skill {ref.skill_id!r}"
        )
        if text is not None:
            self._paths[ref.skill_id] = path
        return text

    async def save(self, request: SaveSkillDocumentRequest) -> None:
        """Atomically and durably write the document if the stored one is the expected one."""
        self._limits.check_size(request)
        path = await self._run(
            lambda: self._save_sync(request), f"cannot persist Skill {request.skill_id!r}"
        )
        self._paths[request.skill_id] = path

    async def delete(self, request: DeleteSkillDocumentRequest) -> None:
        """Delete the document if it is the expected one."""
        await self._run(
            lambda: self._delete_sync(request), f"cannot delete Skill {request.skill_id!r}"
        )
        self._paths.pop(request.skill_id, None)

    async def _run[T](self, work: Callable[[], T], message: str) -> T:
        try:
            return await asyncio.to_thread(work)
        except Timeout as error:
            raise SkillSourceError(
                f"{message}: the directory lock was not acquired within {self._lock_timeout}s"
            ) from error
        except UnicodeDecodeError as error:
            raise SkillSourceError(f"{message}: not valid UTF-8") from error
        except OSError as error:
            raise SkillSourceError(f"{message}: {type(error).__name__}") from error

    def _load_sync(self) -> tuple[SkillSourceSnapshot, dict[str, Path], dict[str, _Entry]]:
        if not self._root.exists():
            return SkillSourceSnapshot(), {}, {}
        if not self._root.is_dir():
            raise SkillSourceError(f"Skill source {self.source_id!r} root is not a directory")
        with self._lock:
            names = self._names()
            if len(names) > self._limits.max_documents:
                raise SkillSourceError(
                    f"Skill source {self.source_id!r} holds more than"
                    f" {self._limits.max_documents} documents"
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
                        errors[name] = (
                            f"duplicate skill_id, already defined in {paths[skill_id].name}"
                        )
                        continue
                    paths[skill_id] = self._root / name
                documents[name] = text
        return SkillSourceSnapshot(documents=documents, errors=errors), paths, entries

    def _names(self) -> list[str]:
        with os.scandir(self._root) as listing:
            return sorted(entry.name for entry in listing if _is_document(entry.name))

    def _count(self) -> int:
        with os.scandir(self._root) as listing:
            return sum(1 for entry in listing if _is_document(entry.name))

    def _read(self, path: Path) -> tuple[str, tuple[int, int, int]]:
        listed = os.lstat(path)
        if stat.S_ISLNK(listed.st_mode):
            raise SkillSourceError("symbolic links are not allowed")
        if not stat.S_ISREG(listed.st_mode):
            raise SkillSourceError("not a regular file")
        if listed.st_size > self._limits.max_document_bytes:
            raise SkillSourceError(
                f"exceeds the {self._limits.max_document_bytes}-byte document limit"
            )
        descriptor = os.open(path, os.O_RDONLY | _NOFOLLOW | _BINARY)
        with os.fdopen(descriptor, "rb") as handle:
            opened = os.fstat(handle.fileno())
            if (opened.st_dev, opened.st_ino) != (listed.st_dev, listed.st_ino):
                raise SkillSourceError("file changed while it was being read")
            data = handle.read(self._limits.max_document_bytes + 1)
        if len(data) > self._limits.max_document_bytes:
            raise SkillSourceError(
                f"exceeds the {self._limits.max_document_bytes}-byte document limit"
            )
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

    def _locked_current(self, skill_id: str) -> tuple[Path, str | None]:
        if not self._root.is_dir():
            return self._root / f"{skill_id}.yaml", None
        with self._lock:
            return self._current(skill_id)

    def _current(self, skill_id: str) -> tuple[Path, str | None]:
        """Return the file of a Skill and its text; call with the lock held.

        The file named by the last load wins; ``<skill_id>.yaml`` is the
        fallback for Skills created since, possibly by another process.
        """
        default = self._root / f"{skill_id}.yaml"
        known = self._paths.get(skill_id, default)
        for path in dict.fromkeys((known, default)):
            try:
                return path, self._read(path)[0]
            except FileNotFoundError:
                continue
        return known, None

    def _save_sync(self, request: SaveSkillDocumentRequest) -> Path:
        self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self._lock:
            path, current = self._current(request.skill_id)
            if not request.plan(StoredSkillDocument(content=current)):
                return path
            if current is None:
                self._limits.check_capacity(
                    SourceCapacityCheck(skill_id=request.skill_id, stored_documents=self._count())
                )
            _refuse_link(path)
            descriptor, name = tempfile.mkstemp(dir=self._root, prefix=".skill-", suffix=".tmp")
            temporary = Path(name)
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(request.document.encode())
                    handle.flush()
                    os.fsync(handle.fileno())
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
            _sync_directory(self._root)
        return path

    def _delete_sync(self, request: DeleteSkillDocumentRequest) -> None:
        if not self._root.is_dir():
            return
        with self._lock:
            path, current = self._current(request.skill_id)
            if not request.plan(StoredSkillDocument(content=current)):
                return
            _refuse_link(path)
            path.unlink()
            _sync_directory(self._root)


def _is_document(name: str) -> bool:
    return name.endswith((".yaml", ".yml")) and not name.startswith(".")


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
    "DEFAULT_MAX_DOCUMENT_BYTES",
    "LOCK_FILE",
    "DeleteSkillDocumentRequest",
    "FilesystemSkillSource",
    "FilesystemSkillSourceConfig",
    "SaveSkillDocumentRequest",
    "SkillSource",
    "SkillSourceSnapshot",
    "SourceCapacityCheck",
    "SourceLimits",
    "StoredSkillDocument",
]
