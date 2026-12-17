# Configuration

`SkillManagerConfig` is immutable and rejects unknown fields.

| Field | Default | Purpose |
|---|---|---|
| `allow_agent_skill_creation` | `True` | Accept agent-generated revisions |
| `require_human_approval` | `False` | Hold generated revisions for review |
| `max_document_bytes` | `1_000_000` | YAML input limit |
| `capability_candidate_limit` | `50` | MCP candidates per name (1-1000) |
| `capability_concurrency` | `8` | Capability names resolved at the same time per bundle (1-256) |
| `capability_type` | `None` | Only resolve MCP capabilities of this `CapabilityType` |
| `capability_server_id` | `None` | Only resolve MCP capabilities from this server |
| `capability_filter` | `None` | Extra `Capability -> bool` predicate for resolved capabilities |
| `include_unhealthy_capabilities` | `False` | Also resolve capabilities of unhealthy servers |
| `capability_cache_size` | `1024` | Bounded cache; zero disables |
| `feedback_context_limit` | `20` | Rejections supplied when regenerating, applied within the request's tenant |
| `dependency_max_steps` | `100_000` | Candidate selections one dependency resolution may try |
| `error_history_size` | `100` | Maximum observability sink failures retained in `manager.observability_errors`; does not include XAI evidence failures |

`SkillManager` takes a single `SkillManagerSetup`: the config plus every
collaborator (`sources`, `registry`, `discovery`, `validator`,
`feedback_manager`, `mcp_runtime`, `refresh_engine`, `xai_runtime`,
`observability_sink`). Omitted collaborators get defaults; `validator` defaults to
no extra validation beyond the models. Every source needs a unique, valid
`source_id`. `xai_runtime` must be strict (`FailureMode.STRICT` or `FAIL_CLOSED`)
with at least one plugin; the default keeps evidence in memory only, which is not
durable (see [agxai evidence](../integrations/observability.md#agxai-evidence-mandatory)). `manager.setup` and `manager.config` are
read-only properties.

```python
from skill_manager import SkillManager, SkillManagerConfig, SkillManagerSetup

manager = SkillManager(
    SkillManagerSetup(
        config=SkillManagerConfig(
            require_human_approval=True,
            max_document_bytes=250_000,
            capability_cache_size=256,
            capability_concurrency=4,
        )
    )
)
```

## One request object per operation

Every public operation takes exactly one frozen request object, with no
positional shortcuts or aliases: `list_skills(SkillQuery())`,
`refresh(RefreshRequest())`, `remove_skill(RemoveSkillRequest(skill_id=...))`,
`discover(DiscoverSkillsRequest(...))`, `approve_skill(ApproveSkillRequest(...))`
and so on. Extension ABCs follow the same rule (`SkillRegistry.get(SkillRef)`,
`DiscoveryProvider.index(IndexSkillsRequest)`). Invalid input (for example
`top_k=0`, blank rejection feedback or a credential-like key anywhere in request
metadata) raises `pydantic.ValidationError` when the request is built, before the
manager is called.

## Persistence of review state

Pending revisions are written to their source like any other Skill, so the review
queue survives a restart. Approval evidence lives in the feedback-manager store and
is bound to the Skill's `skill_id`, `revision` and `content_digest`. The default
`FeedbackManager` keeps that evidence **in memory**: after a restart, approvals
cannot be verified and agent-generated `ACTIVE` Skills are reloaded as
`PENDING_APPROVAL` (when `require_human_approval=True`). Inject a feedback manager
with a persistent store when approvals must survive restarts. See
[Governance](../guide/governance.md).

## Closing

Use `async with SkillManager(...)` or call `await manager.aclose()`. Closing stops
the scheduler started by `schedule_refresh`, waits for in-flight operations, then
closes only the defaults the manager created (discovery provider, feedback manager,
registry and XAI runtime). Injected sources, registries, discovery providers,
downstream runtimes and sinks remain caller-owned. Cleanup failures are sanitized
and aggregated into one `ExceptionGroup`; calling `aclose()` again retries only
the resources that failed, and is a no-op once all are closed. Every operation
started after closing begins raises `SkillManagerClosedError`. See
[closing](../guide/operations.md#closing).

The package reads no environment variables. Examples use the variables listed in
[.env.example](https://github.com/smuniharish/agskillmanager/blob/master/.env.example).
