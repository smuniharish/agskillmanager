# Architecture

```mermaid
flowchart TD
    source["SkillSource (YAML snapshot)"] --> validate["Strict parser and SkillValidator"]
    generator["SkillGenerator"] -->|candidate revision| approval["Human approval (feedback-manager)"]
    approval -->|approved| registry
    validate --> registry["SkillRegistry"]
    registry --> discovery["DiscoveryProvider and dependency resolver"]
    discovery --> bundle["SkillBundle"]
    mcp["MCP capability resolution"] --> bundle
    bundle --> agent["Your agent runtime"]
    refresh["refresh-engine"] -.->|updates| source
    registry -.->|decisions and events| telemetry["agxai and OpenTelemetry"]
```

The manager coordinates lifecycle policy. Generators supply candidates;
feedback-manager records reviews; refresh-engine updates external resources;
agxai and OTel receive decisions and events.

Core imports no optional framework. Optional implementations live in explicit
modules. Models are deeply immutable, extra-forbid Pydantic data. Every public
operation and extension method takes one typed request object. I/O and extension
methods are async; filesystem/YAML work runs in threads where needed.

Mutations are serialized by one mutation lock and run to completion even when the
caller is cancelled. Writes across source, registry and feedback-manager use
compensation rather than one transaction: each step is a conditional write, a
failure restores the exact previous state, and a failed compensation raises
`SkillRollbackError`. Decisions are resumable, so a retry completes a partially
applied approval or rejection. In-process caches and error histories are bounded, and a
failing source does not stop the others. Discovery results are re-validated by the
manager; capability requirements resolve concurrently (bounded by
`capability_concurrency`) and keep the router's ranking.

Source writes are conditional on the expected document under a lock shared by
every process (a directory file lock, or a PostgreSQL advisory lock), and
registries use compare-and-swap; PostgreSQL additionally guarantees a single active
revision per name/version. A stale manager gets `SkillConflictError` rather than
overwriting newer work. Errors from injected components are sanitized at the
manager boundary.

Application-created collaborators are application-owned; the manager closes only
the defaults it creates. Pending Skills are persisted to sources; restart-safe
approval needs a persistent feedback store. See
[Sources and storage](../guide/storage.md) and [Governance](../guide/governance.md).
