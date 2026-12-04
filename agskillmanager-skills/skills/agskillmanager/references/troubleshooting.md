# Troubleshooting

- Missing discovery: inspect lifecycle, filters and `source_errors`.
- Agent Skill back in PENDING_APPROVAL after restart: configure a persistent
  FeedbackManager store; in-memory approval evidence is lost on restart.
- REJECTED document ignored on load: its rejection event is not in the feedback
  store; use a persistent store or set `retain_unverified_rejections=True`.
- Document ignored on load: duplicate YAML keys, secret-like keys, symlinks,
  oversized files and duplicate Skill IDs are reported in `source_errors`; the last
  good revision is kept.
- `SkillRollbackError`: a failed write could not be compensated; inspect
  `exceptions[0]` for the original failure and refresh to resynchronize.
- `SkillManagerClosedError`: the manager was closed; create a new one. If
  `aclose()` failed, call it again to retry the resources that failed.
- `SkillEvidenceError`: AGXAI evidence could not be recorded (nothing changed) or
  its run could not be finished (the operation was applied).
- `source_errors` reason withheld or locator `document-<hash>`: a custom source's
  details are hidden on purpose; check that source's own logs.
- "raised by an injected component or library; its message is withheld": the
  message and its whole cause chain are hidden on purpose; log inside that component.
- `SkillConflictError` naming several documents: two files declare one Skill ID;
  keep one and remove the others, then retry.
- `SkillConflictError` from PostgreSQL `ensure_schema()`: equivalent active
  versions such as `1.0` and `1.0.0`; keep one active and call it again.
- `SkillDependencyError` on large graphs: raise `dependency_max_steps`.
- Missing capability: register/refresh MCP servers and use exact names or IDs.
- PostgreSQL on Windows: use an asyncio SelectorEventLoop.
- Optional import failure: install the named extra.
- Telemetry absent: inspect bounded observability errors and actual backend ingestion.
- Conflict: create a new revision ID; do not mutate immutable content.
