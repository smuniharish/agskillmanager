# Troubleshooting

| Symptom | Check |
|---|---|
| Missing discovery result | Only active revisions are searchable; inspect pending Skills and filters |
| Missing Skill with `SkillSourceError` | Inspect `source_errors`; an unreadable source may contain it |
| Document ignored on load | `source_errors` reports duplicate YAML keys, secret-like keys, symlinks, oversized files and duplicate Skill IDs; the last good revision is kept |
| Agent becomes pending on reload | Approval evidence is not verifiable: use a persistent feedback store containing the resolved approval |
| `SkillRollbackError` | A failed write could not be compensated; inspect `exceptions[0]`, fix the backend and `refresh(RefreshRequest())` |
| `SkillManagerClosedError` | The manager was closed; create a new one |
| `SkillDependencyError` on a large catalog | Resolution exceeded `dependency_max_steps`; raise it or simplify constraints |
| `TypeError` about a missing argument | Every operation now takes one request object, for example `list_skills(SkillQuery())` |
| Capability cannot resolve | Configure `MCPRuntime`, refresh servers, use exact names or IDs |
| Import requests an extra | Install the extra named by `OptionalDependencyError` |
| PostgreSQL fails on Windows | Run psycopg on `asyncio.SelectorEventLoop` |
| Active revision conflict | Use a new version or explicitly resolve the existing revision |
| Telemetry missing | Inspect `observability_errors`, exporters and collector readiness |
| Metadata rejected | Remove credentials and credential-like keys at every nesting level |

Do not catch and ignore package exceptions. Report enough sanitized context to
identify the operation without logging Skills containing private data.
