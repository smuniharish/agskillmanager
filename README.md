<p align="center">
  <img src="https://raw.githubusercontent.com/smuniharish/agskillmanager/master/docs/assets/logo.svg" width="80" alt="AG Skill Manager">
</p>

# agskillmanager

**Governed, framework-agnostic Skill lifecycle management for AI agents.**

[![CI](https://github.com/smuniharish/agskillmanager/actions/workflows/ci.yml/badge.svg)](https://github.com/smuniharish/agskillmanager/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/agskillmanager)](https://pypi.org/project/agskillmanager/)
[![Documentation](https://readthedocs.org/projects/agskillmanager/badge/?version=latest)](https://agskillmanager.readthedocs.io/en/latest/)
[![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14-blue)](https://github.com/smuniharish/agskillmanager/blob/master/pyproject.toml)
[![Coverage](https://img.shields.io/badge/coverage-100%25-brightgreen)](https://github.com/smuniharish/agskillmanager/actions/workflows/ci.yml)
[![Typed](https://img.shields.io/badge/typing-typed-blue)](https://github.com/smuniharish/agskillmanager/blob/master/src/skill_manager/py.typed)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](https://github.com/smuniharish/agskillmanager/blob/master/LICENSE)

Reusable instructions become application assets: validated, discoverable, versioned,
reviewable and ready to compose. Skill Manager produces a typed `SkillBundle`;
your agent framework owns execution.

## Why Skill Manager?

- Canonical YAML and typed, validated domain models.
- Immutable revision identity, dependency resolution and provenance lineage.
- Async ABC extension points for storage, discovery, generation and telemetry.
- Hybrid keyword, fuzzy and BM25 Skill discovery powered by
  [RetrievalLoom](https://pypi.org/project/retrievalloom/), with pluggable
  embeddings, rerankers and NLI.
- Human approval, rejection and feedback-informed regeneration.
- MCP capability resolution, refresh scheduling and bounded caches.
- Fully configured downstream runtimes stay injectable, including their stores,
  policies, plugins and transport options.
- No LangChain or LangGraph dependency in core. Works with plain Python, Agno,
  CrewAI or any runtime that consumes instructions.

## Install

Python 3.12 through 3.14.

```console
pip install agskillmanager
pip install "agskillmanager[langchain]"     # xstructured generation and embeddings
pip install "agskillmanager[postgres,otel]" # PostgreSQL and OpenTelemetry
pip install "agskillmanager[all]"
```

## Quickstart

```python
import asyncio

from skill_manager import (
    BuildBundleRequest,
    DiscoverSkillsRequest,
    RegisterSkillRequest,
    Skill,
    SkillManager,
    SkillMetadata,
)


async def main() -> None:
    async with SkillManager() as manager:
        skill = await manager.register_skill(
            RegisterSkillRequest(
                skill=Skill(
                    metadata=SkillMetadata(
                        name="incident-review",
                        version="1.0.0",
                        description="Review incidents using verified evidence.",
                    ),
                    instructions=(
                        "Separate confirmed facts from hypotheses.",
                        "Report unresolved risks explicitly.",
                    ),
                )
            )
        )
        matches = await manager.discover(DiscoverSkillsRequest(query="review incident", top_k=1))
        bundle = await manager.build_bundle(BuildBundleRequest(skills=tuple(matches)))
        print(skill.skill_id)
        print("\n".join(bundle.instructions))


asyncio.run(main())
```

Every operation takes exactly one validated request object, for example
`list_skills(SkillQuery())` or `refresh(RefreshRequest())`. Pass a
`SkillManagerSetup(sources=(FilesystemSkillSource(FilesystemSkillSourceConfig(...)),))`
for YAML persistence, or inject a PostgreSQL registry for a shared catalog. Enable
`require_human_approval=True` when generating untrusted instructions: pending Skills
are persisted to the source, and approvals are bound to the Skill's ID, revision
and content digest. The default feedback store is in memory, so agent approvals
cannot be verified after a restart and those Skills return to review; inject a
persistent feedback store for restart-safe approvals. Upgrading from 2.x? Read
[Migrating to 3.0](https://agskillmanager.readthedocs.io/en/latest/getting-started/migration/).

## Hardened by default

- Strict YAML (duplicate keys rejected), bounded documents, and filesystem sources
  that reject symlinks and write atomically.
- Credential-like keys rejected at any depth; deeply immutable models.
- Conditional source writes under a cross-process lock and compare-and-swap
  registries: a stale manager gets `SkillConflictError`, never overwrites newer work.
- Failed writes restore the exact previous state; an uncompensated failure raises
  `SkillRollbackError`. Approvals and rejections resume after partial failures.
  Cancelled mutations finish before `CancelledError` is re-raised, and a closed
  manager raises `SkillManagerClosedError`.
- Source limits enforced before every write; generated Skills revalidated deeply;
  imported rejection evidence verified; injected components' error messages, custom
  source locators and their errors withheld; custom backends' output revalidated.
- Mandatory, strict AGXAI evidence for every governed operation: an operation whose
  evidence cannot be recorded is refused. Inject a durable `xai_runtime` for audits;
  the default keeps evidence in memory.
- Bounded dependency resolution (`dependency_max_steps`) and capability resolution
  concurrency (`capability_concurrency`).

## Container

```console
podman build -t agskillmanager:3.0.0 -f Containerfile .
podman run --rm agskillmanager:3.0.0
```

The multi-stage image runs as a non-root user and verifies the installation by default.

## Customize without losing downstream options

| Runtime | Inject through | Configure in that runtime |
|---|---|---|
| feedback-manager | `SkillManagerSetup(feedback_manager=...)` | Storage, routing, policies and learning |
| mcp-capability-router | `SkillManagerSetup(mcp_runtime=...)` | Registry, retrieval, transport, auth, resilience |
| refresh-engine | `SkillManagerSetup(refresh_engine=...)` | Source, operation, fingerprint, storage and events |
| agxai | `SkillManagerSetup(xai_runtime=...)` (strict or fail-closed, with a plugin) | Provenance, disclosure, explanation and plugins |
| retrievalloom | `SkillManagerSetup(discovery=RetrievalLoomDiscoveryProvider(RetrievalLoomDiscoveryConfig(...)))` | Embeddings, reranker, NLI, indexes, stores and retrieval config |
| xstructured | `GenerateSkillRequest(generator=XStructuredSkillGenerator(XStructuredSkillGeneratorConfig(...)))` | Runnable, repair and structured-output options |

Caller-created collaborators remain caller-owned. See the full
[customization matrix](https://agskillmanager.readthedocs.io/en/latest/integrations/customization/).

## Explore

- [Documentation](https://agskillmanager.readthedocs.io/en/latest/)
- [Runnable examples](https://github.com/smuniharish/agskillmanager/tree/master/examples):
  plain Python, LangGraph, LangChain, approval, PostgreSQL, MCP and OTel.
- [API reference](https://agskillmanager.readthedocs.io/en/latest/api/manager/)
- [Agent Skills](https://github.com/smuniharish/agskillmanager/tree/master/agskillmanager-skills)
- [Contributing](https://github.com/smuniharish/agskillmanager/blob/master/CONTRIBUTING.md)
- [Security](https://github.com/smuniharish/agskillmanager/blob/master/SECURITY.md)
- [Changelog](https://github.com/smuniharish/agskillmanager/blob/master/CHANGELOG.md)

## Development

```console
uv sync --locked --all-extras --all-groups
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync pyrefly check
uv run --no-sync pytest
uv run --no-sync zensical build --strict
```

CI measures 100% line and branch coverage with a PostgreSQL service, checks Python
3.12–3.14, validates docs and verifies a core wheel without optional frameworks.
Service/model examples are live-tested when their documented environment variables
are set. Never commit credentials.

Licensed under [Apache-2.0](https://github.com/smuniharish/agskillmanager/blob/master/LICENSE).
