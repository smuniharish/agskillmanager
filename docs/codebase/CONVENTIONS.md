# Coding conventions

## Naming rules

| Item | Convention | Example |
|---|---|---|
| Python files and functions | `snake_case` | `test_public_api.py`, `build_bundle` |
| Private symbols | Leading underscore | `_decision_event` |
| Models and interfaces | `PascalCase`, descriptive suffixes | `GenerateSkillRequest`, `SkillRegistry` |
| Constants and example environment variables | `UPPER_SNAKE_CASE` | `MAX_REVISION`, `SKILL_MANAGER_MCP_URL` |

## Formatting and linting

Ruff formats and lints for Python 3.12 syntax and 100-character lines. Its rules
include import order, Google-style docstrings, async pitfalls, common security
checks and type-only imports. The manifest contains the file-specific exclusions.
Run `uv run --no-sync ruff check .`, `uv run --no-sync ruff format --check .` and
`uv run --no-sync pyrefly check` before proposing a change.

## Import and module conventions

Imports group standard-library, third-party and package modules. Use absolute
`skill_manager` imports and `TYPE_CHECKING` for types not needed at runtime.
Pydantic annotations used by model fields must remain available at runtime.
Explicit `__all__` lists define the supported public exports; framework extras
are imported through their adapter modules.

## Error and logging conventions

Request construction surfaces Pydantic validation errors. The manager uses
domain exceptions for lifecycle conflicts, invalid evidence and failed writes;
compensation failures carry a `SkillRollbackError` exception group. The public
boundary sanitizes foreign messages and exception chains. Logging uses the
standard library with stable event names and structured `extra` fields.
Keep instructions, secrets and raw third-party error text out of those fields.

## Testing conventions

Place focused regressions in the corresponding `tests/` area, use fixtures and
inject collaborators rather than patching manager internals, and preserve the
CI line and branch coverage gate. Run backend contracts when adding a source
or registry.

## Evidence

- [Contributor guide](https://github.com/smuniharish/agskillmanager/blob/master/CONTRIBUTING.md)
  and [tool configuration](https://github.com/smuniharish/agskillmanager/blob/master/pyproject.toml)
- [Public exports](https://github.com/smuniharish/agskillmanager/blob/master/src/skill_manager/__init__.py)
  and [exception redaction](https://github.com/smuniharish/agskillmanager/blob/master/src/skill_manager/_redaction.py)
- [Backend contract tests](https://github.com/smuniharish/agskillmanager/blob/master/src/skill_manager/testing.py)
