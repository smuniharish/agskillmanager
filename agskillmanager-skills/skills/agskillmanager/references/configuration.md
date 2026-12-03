# Configuration

`SkillManagerConfig` controls agent creation, approval, document size, MCP
resolution (`capability_candidate_limit`, `capability_type`,
`capability_server_id`, `capability_filter`, `include_unhealthy_capabilities`,
`capability_cache_size`), feedback context and bounded error history.
Pass it as `SkillManagerSetup(config=...)`, together with the sources and
collaborators, to `SkillManager(setup)`.
Default approval is false; explicitly enable it for generated instructions.

Use a persistent source for approved YAML. Pending revisions live in the registry.
For restart-safe review, persist both registry and feedback-manager state.
Otherwise approvals cannot be verified after restarting and source agents return
to review.

Every operation input is a frozen request model (`LoadSkillRequest`,
`DiscoverSkillsRequest`, `RegisterSkillRequest`, `GenerateSkillRequest`,
`ApproveSkillRequest`, `RejectSkillRequest`, `BuildBundleRequest`, `SkillQuery`,
`ScheduleRefreshRequest`). Invalid values such as `top_k=0`, blank rejection
feedback or credential-like feedback metadata keys raise `pydantic.ValidationError`
when the request is built.
