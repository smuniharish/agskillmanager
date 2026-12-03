# Architecture

Sources return `SkillSourceSnapshot`s (locator-to-YAML documents plus per-locator
errors). The manager parses them with a strict YAML loader, validates them into a
registry, indexes discovery, governs lifecycle and returns bundles. Frameworks
execute the instructions. Sources, registries and framework clients remain independent.

Writes go to the source first, then to the registry. A failed registry write
restores or deletes the source document; if that compensation fails the manager
raises `SkillRollbackError`. Mutations are serialized by one in-process lock and
run to completion even when the caller is cancelled; `CancelledError` is
re-raised afterwards.

Injected resources remain caller-owned. `aclose()` stops the scheduler, waits for
in-flight operations and closes only the defaults the manager created (discovery,
feedback manager, registry). Later calls raise `SkillManagerClosedError`.

Keep a single manager for a catalog's in-process writes. Across processes the
registry uses compare-and-swap (use the PostgreSQL registry), but sources are
written first, so concurrent cross-process writes of the same Skill ID can make a
source diverge until the next refresh.
