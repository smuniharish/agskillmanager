"""Lazy imports for optional extras."""

from __future__ import annotations

from importlib import import_module
from typing import Any

from skill_manager.errors import OptionalDependencyError


def optional_import(module: str, extra: str) -> Any:
    """Import an optional dependency, naming the extra to install when it is missing.

    Only a missing ``module`` (or one of its parent packages) means the extra
    is not installed. When the module is installed but one of its own
    dependencies is missing, the error names that dependency instead. Any
    other import-time failure propagates unchanged.

    Raises:
        OptionalDependencyError: If ``module`` or one of its dependencies is missing.
    """
    try:
        return import_module(module)
    except ModuleNotFoundError as error:
        missing = error.name or ""
        if missing == module or module.startswith(missing + "."):
            raise OptionalDependencyError(
                f"this integration requires the {extra!r} extra:"
                f" pip install 'agskillmanager[{extra}]'"
            ) from error
        raise OptionalDependencyError(
            f"{module!r} is installed but its dependency {missing!r} is missing;"
            f" reinstall the {extra!r} extra: pip install 'agskillmanager[{extra}]'"
        ) from error
