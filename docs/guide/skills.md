# Skills and bundles

A `Skill` is deeply immutable Pydantic data, not executable code. It contains:

- Generated `skill_id` (`sk_` plus a ULID), positive `revision` and name/version metadata.
- Instructions, prompts, resources, dependencies and required capabilities.
- Provenance: origin, source, creation time and parent IDs.
- Lifecycle: `ACTIVE`, `PENDING_APPROVAL` or `REJECTED`.
- Governance: feedback event IDs, reviewer and reason.

Use `dump_skill_yaml(skill)` and
`await parse_skill_yaml(SkillYamlDocument(content=text, max_bytes=...))` for canonical
serialization and validated input. YAML parsing runs off the event loop, rejects
duplicate keys at any depth and enforces a document-size limit. Credential-like
keys are rejected anywhere in metadata, generation context and prompt names.
Nested mappings are read-only; derive changed data with `skill.replace(**changes)`,
which validates the result.

Register new content under a new ID. Idempotently writing the same revision is
allowed; changing instructions in place is not. Name/version lookup
(`LoadSkillRequest(name_or_skill_id="summarize-ticket", version="1.0.0")`) selects
an active revision; ID lookup can inspect pending and rejected revisions.
`list_skills(SkillQuery(states=frozenset({...}), origins=frozenset({...})))` filters
the catalog by lifecycle state and origin; `list_skills(SkillQuery())` lists
everything, ordered by Skill ID. `remove_skill(RemoveSkillRequest(skill_id=...))`
removes an active or pending Skill; rejected revisions are retained.

`build_bundle(BuildBundleRequest(skills=(...), metadata={...}))` resolves
dependency-first order, combines instructions and resources, checks prompt-key
conflicts and resolves MCP requirements. It returns validated application data;
it neither runs an agent nor grants authorization. The same resolver is public as
`resolve_dependencies(ResolveDependenciesRequest(roots=(...), catalog=(...), max_steps=...))`.
