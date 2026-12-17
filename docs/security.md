# Security

Skills are instructions, not trusted code. Validate and authorize them before
passing a bundle to an agent with tools. Enable human approval for untrusted
generation. The package does not authenticate reviewers.

- YAML is parsed with a strict safe loader: duplicate keys are rejected at any
  depth and document size is bounded (`max_document_bytes`).
- Filesystem sources open files without following symbolic links, refuse links,
  non-regular files, path escapes and files swapped between listing and reading,
  and write atomically under a directory lock.
- Document size and count limits are enforced before every write, so storage
  never holds a document that cannot be loaded.
- The manager revalidates Skills from generators and validators, including
  invalid nested models built with `model_construct`.
- Credential-like keys (`api_key`, `token`, `password`, `authorization`,
  `secret`, ...) are rejected at any nesting depth in request and feedback
  metadata, generation context and prompt names.
- Approvals are bound to the Skill's `skill_id`, `revision` and `content_digest`.
  The manager checks approval evidence, including reviewer and reason, on load.
  Unverifiable agent approvals are demoted to review, never trusted. Rejection
  evidence of loaded `REJECTED` documents is verified against the feedback store;
  fabricated or mismatched evidence is refused.
- Error messages of injected components and third-party libraries are withheld
  from callers, `source_errors`, logs, events and evidence. A foreign error is
  replaced by one of the same category naming only its type, and the replacement
  applies to the whole `__cause__`/`__context__` chain and to exception-group
  members, so `str`, `repr`, `args` and `traceback.format_exception` of a raised
  error never contain a foreign message. Custom sources' locators are hashed and
  their error text is withheld in `source_errors`, so a source cannot leak a DSN
  or token through either.
- Snapshots returned by custom sources and Skills returned by custom registries
  are revalidated (including `model_construct`-built instances) and checked
  against the request: a registry answering with another Skill, an inactive or
  wrong version, or an unsorted or duplicated list is refused. A malformed
  snapshot fails only its own source; the last good revision is kept.
- Feedback lookups are tenant-scoped by the request's `ExecutionContext`: decision
  retries and replays, and the rejections passed to a generator, only see events of
  the same tenant (or only unscoped events without a tenant), and returned events
  are re-checked. The parent copy passed to a generator omits reviewer attribution
  and decision reasons; only the scoped feedback list carries review text. The
  catalog itself is shared, so the application must enforce access to its Skills.
- AGXAI evidence is mandatory and strict: an operation whose evidence cannot be
  recorded is refused. Evidence holds identifiers, digests and states only.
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
