# Security

Skills are instructions, not trusted code. Validate and authorize them before
passing a bundle to an agent with tools. Enable human approval for untrusted
generation. The package does not authenticate reviewers.

- YAML is parsed with a strict safe loader: duplicate keys are rejected at any
  depth and document size is bounded (`max_document_bytes`).
- Filesystem sources refuse symbolic links, non-regular files and path escapes,
  bound the number of documents (`max_documents`) and write atomically.
- Credential-like keys (`api_key`, `token`, `password`, `authorization`,
  `secret`, ...) are rejected at any nesting depth in request and feedback
  metadata, generation context and prompt names.
- Approvals are bound to the Skill's `skill_id`, `revision` and `content_digest`;
  approval evidence is re-verified on every load and never covers changed content.
  Unverifiable agent approvals are demoted to review, never trusted.
- Discovery provider results are re-checked by the manager: only `ACTIVE` catalog
  Skills, deduplicated and capped at `top_k`, are returned.
- Dependency resolution is bounded by `dependency_max_steps`, so adversarial
  catalogs cannot cause unbounded backtracking.
- SQL values are parameterized; identifiers are validated.
- Operational events exclude raw instructions and query text.
- Never store secrets in Skills, feedback, prompts or reviewer reasons.
- Use TLS, scoped credentials, backups and least-privilege storage roles.
- Enforce application access controls for catalogs and MCP servers.

Domain models are deeply immutable: nested mappings are read-only `FrozenDict`
values and tuples replace lists. Use `skill.replace(**changes)` (which validates
the result) to derive new data, and new revisions for content changes.

The [container image](getting-started/installation.md#container-image) runs as a
non-root user and contains only the core wheel and its runtime dependencies.

Report privately through [GitHub security advisories](https://github.com/smuniharish/agskillmanager/security/advisories/new).
See [SECURITY.md](https://github.com/smuniharish/agskillmanager/blob/master/SECURITY.md).
