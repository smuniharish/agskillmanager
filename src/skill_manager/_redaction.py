"""Caller-safe errors: messages written outside this package never reach a caller.

Errors raised by Skill Manager code carry messages that never include
secrets or input values. Errors of injected components and third-party
libraries may carry anything: a DSN with a password, a token, a file path.
Every public coroutine of the package is wrapped by `public`, which keeps
package errors and replaces every foreign error in the raised exception,
its ``__cause__``/``__context__`` chain and exception-group members, with an
error of the same category whose message names only the original type. So
``str``, ``repr``, ``args`` and ``traceback.format_exception`` of what a
caller receives hold no foreign message.
"""

from __future__ import annotations

import asyncio
import functools
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from skill_manager import errors as _errors
from skill_manager.errors import SkillDependencyCycleError, SkillManagerError, SkillRollbackError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine

_PACKAGE = Path(__file__).resolve().parent
# Contract test helpers run inside the package but raise on behalf of injected components.
_CONTRACTS = _PACKAGE / "testing.py"
# Package error classes whose constructor takes one message.
_CATEGORIES = tuple(
    cls
    for cls in vars(_errors).values()
    if isinstance(cls, type)
    and issubclass(cls, SkillManagerError)
    and cls not in {SkillRollbackError, SkillDependencyCycleError}
)
# Longest exception chain kept; deeper links are dropped.
_MAX_DEPTH = 64


def _raised_here(error: BaseException) -> bool:
    """Return whether the innermost frame of ``error``'s traceback is package code."""
    frame = error.__traceback__
    if frame is None:
        return False
    while frame.tb_next is not None:
        frame = frame.tb_next
    filename = Path(frame.tb_frame.f_code.co_filename).resolve()
    return filename.is_relative_to(_PACKAGE) and filename != _CONTRACTS


def trusted(error: BaseException) -> bool:
    """Return whether ``error`` was raised by Skill Manager code, so its message is safe.

    Only package error classes and exception groups qualify: a built-in error
    raised by a C function called from package code also ends in a package
    frame, but its message may quote the input.
    """
    return isinstance(error, SkillManagerError | BaseExceptionGroup) and _raised_here(error)


def describe(error: BaseException) -> str:
    """Return a caller-safe description: the message of package errors, else the type."""
    return str(error) if trusted(error) else type(error).__name__


def redacted(error: BaseException) -> SkillManagerError:
    """Return a new error of ``error``'s category whose message names only its type.

    The category is the nearest Skill Manager error class in the error's
    hierarchy, `SkillManagerError` for foreign errors. Nothing is chained.
    """
    category = next((cls for cls in type(error).__mro__ if cls in _CATEGORIES), SkillManagerError)
    return category(
        f"{type(error).__name__} raised by an injected component or library;"
        " its message is withheld"
    )


def public_error[E: BaseException](error: E) -> E | SkillManagerError:
    """Return ``error`` scrubbed for a caller.

    A package error is kept and its chain scrubbed in place: foreign causes,
    contexts and group members are replaced by `redacted` errors, and a
    suppressed ``__context__`` is dropped. A cancellation is kept the same
    way, with any message removed. A foreign error is replaced by its
    `redacted` error, chained to its scrubbed cause or group members.
    """
    return _Scrubber().scrub(error, inherited=False, depth=0)  # type: ignore[return-value]


class _Scrubber:
    def __init__(self) -> None:
        # Scrubbed result by id, so shared links and cycles are scrubbed once.
        self._done: dict[int, BaseException] = {}

    def scrub(self, error: BaseException, *, inherited: bool, depth: int) -> BaseException:
        done = self._done.get(id(error))
        if done is not None:
            return done
        if isinstance(error, asyncio.CancelledError):
            # A cancellation is kept, but its message may come from anywhere.
            target = asyncio.CancelledError() if error.args else error
            self._done[id(error)] = target
            self._relink(target, error, inherited=False, depth=depth)
            return target
        # Members a package error grouped without raising them, such as a wrapped
        # cancellation, have no traceback: they are trusted only inside a package error.
        own = isinstance(error, SkillManagerError | BaseExceptionGroup) and (
            _raised_here(error) or (inherited and error.__traceback__ is None)
        )
        if not own:
            return self._replace(error, depth)
        self._done[id(error)] = error
        if isinstance(error, BaseExceptionGroup):
            members = [self.scrub(m, inherited=True, depth=depth + 1) for m in error.exceptions]
            if any(new is not old for new, old in zip(members, error.exceptions, strict=True)):
                rebuilt = (
                    SkillRollbackError(
                        # Members of an ExceptionGroup scrub to Exceptions.
                        error.message,
                        cast("list[Exception]", members),
                    )
                    if isinstance(error, SkillRollbackError)
                    else BaseExceptionGroup(error.message, members)
                )
                rebuilt.__traceback__ = error.__traceback__
                self._done[id(error)] = rebuilt
                self._relink(rebuilt, error, inherited=True, depth=depth)
                return rebuilt
        self._relink(error, error, inherited=True, depth=depth)
        return error

    def _relink(
        self, target: BaseException, original: BaseException, *, inherited: bool, depth: int
    ) -> None:
        suppress = original.__suppress_context__
        cause, context = original.__cause__, original.__context__
        target.__cause__ = self._link(cause, inherited=inherited, depth=depth)
        target.__context__ = (
            None if suppress else self._link(context, inherited=inherited, depth=depth)
        )
        target.__suppress_context__ = suppress

    def _link(
        self, link: BaseException | None, *, inherited: bool, depth: int
    ) -> BaseException | None:
        if link is None or depth >= _MAX_DEPTH:
            return None
        return self.scrub(link, inherited=inherited, depth=depth + 1)

    def _replace(self, error: BaseException, depth: int) -> BaseException:
        safe = redacted(error)
        self._done[id(error)] = safe
        if isinstance(error, BaseExceptionGroup) and depth < _MAX_DEPTH:
            members = [self.scrub(m, inherited=False, depth=depth + 1) for m in error.exceptions]
            safe.__cause__ = BaseExceptionGroup(
                f"members of the withheld {type(error).__name__}", members
            )
        else:
            link = error.__cause__ if error.__suppress_context__ else error.__context__
            safe.__cause__ = self._link(link, inherited=False, depth=depth)
        return safe


def public[**P, T](method: Callable[P, Awaitable[T]]) -> Callable[P, Coroutine[Any, Any, T]]:
    """Wrap a public coroutine so whatever it raises is scrubbed by `public_error`.

    A replacement is raised outside the ``except`` block, so the original
    error is not attached as its ``__context__``.
    """

    @functools.wraps(method)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
        try:
            return await method(*args, **kwargs)
        except (Exception, asyncio.CancelledError) as error:
            safe = public_error(error)
            if safe is error:
                raise
        raise safe

    return wrapper


__all__ = ["describe", "public", "public_error", "redacted", "trusted"]
