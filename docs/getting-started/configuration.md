# Configuration

`SkillManagerConfig` is immutable and rejects unknown fields.

| Field | Default | Purpose |
|---|---|---|
| `allow_agent_skill_creation` | `True` | Accept agent-generated revisions |
| `require_human_approval` | `False` | Hold generated revisions for review |
| `max_document_bytes` | `1_000_000` | YAML input limit |
| `capability_candidate_limit` | `50` | MCP candidates per name |
| `capability_type` | `None` | Only resolve MCP capabilities of this `CapabilityType` |
| `capability_server_id` | `None` | Only resolve MCP capabilities from this server |
| `capability_filter` | `None` | Extra `Capability -> bool` predicate for resolved capabilities |
| `include_unhealthy_capabilities` | `False` | Also resolve capabilities of unhealthy servers |
| `capability_cache_size` | `1024` | Bounded cache; zero disables |
| `feedback_context_limit` | `20` | Rejections supplied when regenerating |
| `error_history_size` | `100` | Bounded observability failure history |

`SkillManager` takes a single `SkillManagerSetup`: the config plus every
collaborator (`sources`, `registry`, `discovery`, `validator`,
`feedback_manager`, `mcp_runtime`, `refresh_engine`, `xai_runtime`,
`observability_sink`). Omitted collaborators get defaults.

```python
from skill_manager import SkillManager, SkillManagerConfig, SkillManagerSetup

manager = SkillManager(
    SkillManagerSetup(
        config=SkillManagerConfig(
            require_human_approval=True,
            max_document_bytes=250_000,
            capability_cache_size=256,
        )
    )
)
```

Every operation takes one frozen request object, such as `LoadSkillRequest`,
`DiscoverSkillsRequest` or `ApproveSkillRequest`. Invalid input (for example
`top_k=0`, blank rejection feedback or credential-like feedback metadata keys)
raises `pydantic.ValidationError` when the request is built.

Call `await manager.aclose()` or use an async context manager. Injected sources,
registries, downstream runtimes and sinks remain caller-owned. The manager closes
only its default feedback manager and the scheduler started by `schedule_refresh`.

The package reads no environment variables. Examples use the variables listed in
[.env.example](https://github.com/smuniharish/agskillmanager/blob/master/.env.example).
