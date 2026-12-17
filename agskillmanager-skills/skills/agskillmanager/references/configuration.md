# Configuration

`SkillManagerConfig` controls agent creation (`allow_agent_skill_creation`),
approval (`require_human_approval`), document size (`max_document_bytes`), MCP
resolution (`capability_candidate_limit`, `capability_concurrency`,
`capability_type`, `capability_server_id`, `capability_filter`,
`include_unhealthy_capabilities`, `capability_cache_size`), feedback context
(`feedback_context_limit`), dependency resolution bounds (`dependency_max_steps`)
and bounded observability sink error history (`error_history_size`).
Pass it as `SkillManagerSetup(config=...)`, together with the sources and
collaborators, to `SkillManager(setup)`.
Default approval is false; explicitly enable it for generated instructions.

Pending revisions are persisted to their source, so review queues survive a
restart. Approval evidence lives in the FeedbackManager store and is bound to the
Skill's ID, revision and content digest. With the default in-memory store,
approvals cannot be verified after a restart and agent ACTIVE Skills are reloaded
as PENDING_APPROVAL. Configure a persistent feedback store for restart-safe approvals.
A loaded REJECTED document is kept only when its rejection event verifies; with a
missing or unreadable event it is reported in `source_errors` unless
`retain_unverified_rejections=True` keeps it for audit.

AGXAI evidence is mandatory for every governed operation. `xai_runtime` must use
`FailureMode.STRICT` or `FAIL_CLOSED` with at least one `XAIPlugin`; otherwise
`SkillManagerSetup` raises `ValueError`. The default runtime keeps evidence in a
bounded `InMemorySkillEvidence` plugin, which is not durable; inject a runtime
whose plugin persists evidence for audits. Unrecordable evidence refuses the
operation with `SkillEvidenceError`.

`FilesystemSkillSourceConfig(root=..., source_id=..., max_document_bytes=...,
max_documents=...)` rejects symlinks and non-regular files, reports oversized or
duplicate documents per locator, and fails the whole load beyond `max_documents`.
It finds documents by Skill ID (custom filenames are kept), refuses to write a Skill
defined by several files, and treats a root that is a file as an error.

Every operation input is a single frozen request model (`LoadSkillRequest`,
`DiscoverSkillsRequest`, `RegisterSkillRequest`, `GenerateSkillRequest`,
`ApproveSkillRequest`, `RejectSkillRequest`, `RemoveSkillRequest`,
`BuildBundleRequest`, `SkillQuery`, `RefreshRequest`, `ScheduleRefreshRequest`).
Invalid values such as `top_k=0`, blank rejection feedback or credential-like keys
at any depth of metadata raise `pydantic.ValidationError` when the request is built.
