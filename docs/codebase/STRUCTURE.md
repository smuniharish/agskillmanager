# Codebase structure

## Top-level map

| Path | Purpose |
|---|---|
| `src/skill_manager/` | Library and optional adapters |
| `tests/` | Test suite, split by behavior and integration |
| `examples/` | Runnable offline, model-backed and service-backed workflows |
| `benchmarks/` | Reproducible performance measurement |
| `docs/` | Zensical guides, API reference and contributor documentation |
| `agskillmanager-skills/` | Portable Agent Skill instructions, verifiers and extension examples |
| `scripts/` | Documentation link validation |
| `.github/` | CI, manual live checks and contribution templates |

## Entry points

- Import public models and `SkillManager` from `skill_manager`. The distribution
  has no console script. Applications call the async manager directly.
- Examples have runnable script entry points. The container runs the bundled
  `verify_setup.py` by default.
- GitHub Actions invokes lint, type, test, docs and wheel checks. The live
  service workflow is separate and manual.

## Module boundaries

| Module | Responsibility |
|---|---|
| `api.py` | Lifecycle orchestration, governance and boundary checks |
| `models.py`, `requests.py` | Canonical Skill, bundle and request data; no storage I/O |
| `validation.py`, `sources.py` | Strict YAML parsing and source persistence; no agent execution |
| `registry.py`, `postgres.py` | Revision indexing and conditional writes; PostgreSQL also implements a source |
| `discovery.py`, `resolution.py` | Retrieval and dependency ordering |
| `integrations/langchain.py`, `otel.py` | Optional framework and provider adapters |

## Naming and organization

Library modules and test filenames use snake case. Private implementation
modules, such as `_redaction.py`, have a leading underscore. Python code imports
from `skill_manager` or its named submodules; docs and portable Skill directories
use descriptive names with hyphens where needed.

## Evidence

- [Library source tree](https://github.com/smuniharish/agskillmanager/tree/master/src/skill_manager)
  and [public exports](https://github.com/smuniharish/agskillmanager/blob/master/src/skill_manager/__init__.py)
- [Example inventory](../examples/index.md) and [portable Skill overview](../agent-skills/index.md)
- [Packaging configuration](https://github.com/smuniharish/agskillmanager/blob/master/pyproject.toml)
  and [container command](https://github.com/smuniharish/agskillmanager/blob/master/Containerfile)
