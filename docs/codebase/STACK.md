# Technology stack

## Runtime summary

AG Skill Manager is a typed, asynchronous Python library. It supports Python
3.12 through 3.14 and has no web server or agent framework in core. The project
uses `uv` for dependency resolution and `uv_build` to package `skill_manager`.
The [manifest](https://github.com/smuniharish/agskillmanager/blob/master/pyproject.toml)
sets the supported ranges; the
[lockfile](https://github.com/smuniharish/agskillmanager/blob/master/uv.lock) records resolved versions.

## Production frameworks and dependencies

| Dependency | Supported range | Role |
|---|---|---|
| Pydantic | `>=2.14.4,<3` | Validation and typed models |
| PyYAML | `>=6.0.5,<7` | Reads and writes Skill documents |
| packaging | `>=26.4,<27` | Version normalization and dependency constraints |
| filelock | `>=4.6.1,<5` | Coordinates filesystem writes across processes |
| feedback-manager | `>=0.4.0,<0.5` | Records and queries review decisions |
| retrievalloom | `>=1.1.0,<2` | Indexes and retrieves Skills |
| mcp-capability-router | `>=3.0.1,<4` | Resolves capabilities for bundles |
| refresh-engine | `>=3.0.0,<4` | Refreshes resources and schedules refreshes |
| agxai | `>=2.0.2,<3` | Records evidence and decisions |

Extras add LangChain Core and xstructured (`langchain`), psycopg (`postgres`),
or OpenTelemetry API and SDK (`otel`). `all` installs the three extras.

## Development toolchain

`test` adds pytest, pytest-asyncio, pytest-cov and skills-ref; `lint` provides
Ruff; `types` provides Pyrefly and PyYAML stubs. `dev` includes those three
groups. `docs` builds the Zensical site with mkdocstrings and Griffe. The
`examples` and `models` groups add demo clients and local-model tooling, not
core requirements. CI excludes the model group from its test matrix.

## Key commands

```console
uv sync --locked --all-extras --all-groups --no-group models
uv run --no-sync pytest
uv run --no-sync ruff check .
uv run --no-sync pyrefly check
uv run --no-sync zensical build --strict
uv build
```

## Environment and configuration

The core package takes typed configuration and injected collaborators. Local
examples read environment settings for model endpoints, PostgreSQL, MCP and
telemetry; none are required to import or start the core library. The runtime
container installs the core wheel in a Python 3.14 slim image and runs unprivileged.

## Evidence

- [Project metadata, dependency groups and tool settings](https://github.com/smuniharish/agskillmanager/blob/master/pyproject.toml)
- [Manager configuration](../getting-started/configuration.md)
- [CI matrix](https://github.com/smuniharish/agskillmanager/blob/master/.github/workflows/ci.yml)
  and [container stages](https://github.com/smuniharish/agskillmanager/blob/master/Containerfile)
