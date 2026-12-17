# Testing patterns

## Test stack and commands

pytest is the primary runner (`>=9.2.0`). The project uses pytest-asyncio for
async tests, pytest-cov for line and branch coverage, standard assertions and
`unittest.mock` where a fake collaborator is insufficient.

```console
uv run --no-sync pytest
uv run --no-sync pytest tests/unit tests/manager
uv run --no-sync pytest tests/examples -m "not live"
uv run --no-sync pytest --cov --cov-report=term-missing
```

The full coverage check needs a disposable PostgreSQL database configured as
described in the [contributor guide](https://github.com/smuniharish/agskillmanager/blob/master/CONTRIBUTING.md).

## Test layout

`test_*.py` files are grouped beneath suites such as `unit`, `manager`,
`discovery`, `sources`, `postgres`, `observability`, `integrations`, `examples`,
`skill` and `benchmarks`. `tests/conftest.py` tracks and closes RetrievalLoom
engines opened on a test's event loop. `tests/helpers.py` provides reusable
in-memory sources and controlled generators.

## Test scope matrix

| Scope | Examples | Isolation |
|---|---|---|
| Unit | Models, request schemas, dependency order and public signatures | No remote service |
| Orchestration | Governance, review isolation, partial failure and redaction | Real memory stores and injected test doubles |
| Backend and integration | Filesystem, PostgreSQL, LangChain and telemetry | Temporary directories, disposable DB or test providers |
| Offline end-to-end | Examples and portable Skill verifiers | Local inputs and scripted model replies |
| Live examples | Model endpoints, PostgreSQL, MCP and OTel | Opt-in services; local-model example also needs weights |

## Mocking and isolation

Tests pass collaborators through `SkillManagerSetup` or use pytest's
`monkeypatch` for example adapters, and use temporary directories for file
operations. PostgreSQL tests provision dedicated tables. Platform-specific
symbolic-link checks require permission to create symlinks.

## Coverage and quality signals

CI checks Python 3.12, 3.13 and 3.14 with PostgreSQL and requires 100% line
and branch coverage for `skill_manager`. It also tests lowest direct
dependencies and a clean core wheel without optional frameworks. The manual
workflow checks live services separately. A local run without PostgreSQL or
with skipped service tests is not equivalent to the full CI gate.

## Evidence

- [pytest and coverage configuration](https://github.com/smuniharish/agskillmanager/blob/master/pyproject.toml)
- [Fixture lifecycles](https://github.com/smuniharish/agskillmanager/blob/master/tests/conftest.py)
  and [offline/live example tests](https://github.com/smuniharish/agskillmanager/blob/master/tests/examples/test_examples.py)
- [CI checks](https://github.com/smuniharish/agskillmanager/blob/master/.github/workflows/ci.yml)
  and [live workflow](https://github.com/smuniharish/agskillmanager/blob/master/.github/workflows/live.yml)
