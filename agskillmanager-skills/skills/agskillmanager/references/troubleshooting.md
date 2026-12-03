# Troubleshooting

- Missing discovery: inspect lifecycle, filters and `source_errors`.
- Agent Skill back in PENDING_APPROVAL after restart: configure a persistent
  FeedbackManager store; in-memory approval evidence is lost on restart.
- Document ignored on load: duplicate YAML keys, secret-like keys, symlinks,
  oversized files and duplicate Skill IDs are reported in `source_errors`; the last
  good revision is kept.
- `SkillRollbackError`: a failed write could not be compensated; inspect
  `exceptions[0]` for the original failure and refresh to resynchronize.
- `SkillManagerClosedError`: the manager was closed; create a new one.
- `SkillDependencyError` on large graphs: raise `dependency_max_steps`.
- Missing capability: register/refresh MCP servers and use exact names or IDs.
- PostgreSQL on Windows: use an asyncio SelectorEventLoop.
- Optional import failure: install the named extra.
- Telemetry absent: inspect bounded observability errors and actual backend ingestion.
- Conflict: create a new revision ID; do not mutate immutable content.
