# AG Skill Manager

<img src="assets/logo.svg" alt="AG Skill Manager" width="72">

**Validate, review and reuse agent instructions in Python.**

Keep reusable instructions in a versioned Skill catalog, with optional human
review for generated revisions. Find the Skills your agent needs and resolve
their dependencies and MCP capabilities into a typed `SkillBundle`. Your
application decides how to use that bundle.

| Start here | What you will learn |
|---|---|
| [Quickstart](getting-started/quickstart.md) | Register, discover and compose Skills |
| [Migrating to 3.0](getting-started/migration.md) | One request object per call and hardened behavior |
| [Governance](guide/governance.md) | Generate, reject, improve and approve |
| [Customization](integrations/customization.md) | Bring your own stores, providers and runtimes |
| [Examples](examples/index.md) | Frameworks, PostgreSQL, MCP and OTel |
| [API reference](api/manager.md) | Public signatures and contracts |

Core installation has no LangChain or LangGraph dependency. Every application
extension point is an asynchronous ABC; optional integrations live in extras.
