# Architecture

## Architectural style

`SkillManager` is an application-facing orchestrator. Frozen request and domain
models carry data between the manager and async collaborators. Storage,
retrieval, generation and review evidence have separate contracts; the
application owns agent execution and access policy.

## System flow

```mermaid
flowchart LR
    App[Application] -->|Typed request| Manager[SkillManager]
    Source[YAML source] -->|Load and validate| Manager
    Generator[Optional generator] -->|Candidate| Manager
    Manager <-->|Review and verify| Feedback[Feedback Manager]
    Manager -->|Record evidence| XAI[AGXAI]
    Manager <-->|Conditional mutation| Store[Source and registry]
    Store -->|Active revisions| Search[Discovery and resolution]
    Search --> Bundle[Typed SkillBundle]
    MCP[MCP router] -->|Capabilities| Bundle
    Bundle --> App
```

1. The application builds a request object and calls the manager.
2. The manager loads the catalog and validates source documents or generator output.
3. Governance checks lifecycle state and review evidence; generated revisions
   can wait for approval. AGXAI records evidence for governed operations.
4. The manager coordinates conditional source and registry writes. If a
   later step fails, it attempts to restore the prior state.
5. Discovery and bundle operations resolve active revisions, dependencies and
   requested MCP capabilities. The manager returns data to the application.

## Layer and module responsibilities

| Boundary | Owns | Leaves to others |
|---|---|---|
| Manager (`api.py`) | Review policy, mutation order, source reconciliation and bundle assembly | Authentication, tenant catalog authorization and execution |
| Domain models (`models.py`) | Revision identity, lifecycle invariants and content digest | I/O and evidence lookup |
| Sources and registries (`sources.py`, `registry.py`) | Persistence and compare-and-swap | Review policy |
| Evidence adapter (`_xai.py`) | Evidence and decision pairing, run ownership and failure handling | Durable retention unless the caller provides it |

## Reused patterns

- **Dependency injection:** `SkillManagerSetup` accepts collaborators as
  constructed objects. The caller closes the objects it supplies.
- **Compare-and-swap and compensation:** source and registry writes detect
  concurrent changes and restore prior data when a later step fails.
- **Asynchronous lifecycle:** an operation gate tracks active calls and defers
  closing until they finish. Refresh scheduling delegates to refresh-engine.

## Known architectural risks

- Sources, registries and evidence stores do not share one transaction.
  Compensation failures require operator attention and reconciliation.
- In-memory review and XAI stores cannot establish durable approval history.
- Tenant-scoped feedback is separate from application authorization of the
  catalog itself.

## Evidence

- [Architecture overview](../architecture/index.md)
- [Manager setup and ownership](https://github.com/smuniharish/agskillmanager/blob/master/src/skill_manager/config.py)
- [Write and compensation flow](../guide/storage.md#write-and-compensation-flow)
- [Governance persistence](../guide/governance.md#persistence-and-restarts)
