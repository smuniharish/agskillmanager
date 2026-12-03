# Configuration

`SkillManagerConfig` controls agent creation (`allow_agent_skill_creation`),
approval (`require_human_approval`), document size (`max_document_bytes`), MCP
resolution (`capability_candidate_limit`, `capability_concurrency`,
`capability_type`, `capability_server_id`, `capability_filter`,
`include_unhealthy_capabilities`, `capability_cache_size`), feedback context
(`feedback_context_limit`), dependency resolution bounds (`dependency_max_steps`)
and bounded error history (`error_history_size`).
Pass it as `SkillManagerSetup(config=...)`, together with the sources and
collaborators, to `SkillManager(setup)`.
Default approval is false; explicitly enable it for generated instructions.

Pending revisions are persisted to their source, so review queues survive a
restart. Approval evidence lives in the FeedbackManager store and is bound to the
Skill's ID, revision and content digest. With the default in-memory store,
approvals cannot be verified after a restart and agent ACTIVE Skills are reloaded
as PENDING_APPROVAL. Configure a persistent feedback store for restart-safe approvals.
REJECTED documents are kept on load so rejection history is never lost.

`FilesystemSkillSourceConfig(root=..., source_id=..., max_document_bytes=...,
max_documents=...)` rejects symlinks and non-regular files, reports oversized or
duplicate documents per locator, and fails the whole load beyond `max_documents`.

Every operation input is a single frozen request model (`LoadSkillRequest`,
`DiscoverSkillsRequest`, `RegisterSkillRequest`, `GenerateSkillRequest`,
`ApproveSkillRequest`, `RejectSkillRequest`, `RemoveSkillRequest`,
`BuildBundleRequest`, `SkillQuery`, `RefreshRequest`, `ScheduleRefreshRequest`).
Invalid values such as `top_k=0`, blank rejection feedback or credential-like keys
at any depth of metadata raise `pydantic.ValidationError` when the request is built.
