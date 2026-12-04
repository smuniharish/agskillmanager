# Troubleshooting

| Symptom | Check |
|---|---|
| Missing discovery result | Only active revisions are searchable; inspect pending Skills and filters |
| Missing Skill with `SkillSourceError` | Inspect `source_errors`; an unreadable source may contain it |
| Document ignored on load | `source_errors` reports duplicate YAML keys, secret-like keys, symlinks, oversized files and duplicate Skill IDs; the last good revision is kept |
| Agent becomes pending on reload | Approval evidence is not verifiable: use a persistent feedback store containing the resolved approval |
| `SkillRollbackError` | A failed write could not be compensated; inspect `exceptions[0]`, fix the backend and `refresh(RefreshRequest())` |
| `SkillConflictError` "changed concurrently" / "outside this manager" | Another manager or program changed the document; `refresh(RefreshRequest())` and retry |
| `SkillEvidenceError` | AGXAI evidence could not be recorded (nothing changed; retry) or a run could not be finished (the operation *was applied*); check the runtime's plugins |
| `ValueError` from `SkillManagerSetup` about `xai_runtime` | Use `FailureMode.STRICT` or `FAIL_CLOSED` and register at least one `XAIPlugin` |
| `SkillConflictError` "defined by several documents" | Two files declare one `skill_id`; delete or rename one |
| `SkillConflictError` from `ensure_schema()` | Equivalent active versions (`1.0`, `1.0.0`); keep one active, then call it again |
| `source_errors` value is "the reason reported by a custom source is withheld" | Custom-source reasons and locators are hidden; check the source's own logs |
| `SkillSourceLimitError` | The document is larger than `max_document_bytes`, or the source holds `max_documents` documents |
| `REJECTED` document ignored on load | Its rejection evidence is not in the feedback store; use a persistent store or set `retain_unverified_rejections=True` |
| Message "raised by an injected component" | The named type was raised by a source, registry, provider or library; its message is withheld everywhere, so reproduce with logging inside that component |
| Approval or rejection failed part-way | Retry the same request; it resumes the same feedback event |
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
