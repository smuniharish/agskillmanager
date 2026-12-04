# Architecture

Sources return `SkillSourceSnapshot`s (locator-to-YAML documents plus per-locator
errors). The manager parses them with a strict YAML loader, validates them into a
registry, indexes discovery, governs lifecycle and returns bundles. Frameworks
execute the instructions. Sources, registries and framework clients remain independent.

Registration and removal write the source, then the registry; approval and
rejection compare-and-swap the registry, then write the source. Every source write
is conditional on the expected document. A failure restores the exact previous
state; if that compensation fails the manager raises `SkillRollbackError`. Mutations are serialized by one in-process lock and
run to completion even when the caller is cancelled; `CancelledError` is
re-raised afterwards.

Injected resources remain caller-owned. `aclose()` stops the scheduler, waits for
in-flight operations and closes only the defaults the manager created (discovery,
feedback manager, registry, XAI runtime). Later calls raise `SkillManagerClosedError`.
A failed or cancelled close can be retried; released resources are never closed twice.

Custom sources and registries are untrusted: their snapshots and answers are
revalidated, their locators and error text are withheld from `source_errors`, and
every governed operation records mandatory AGXAI evidence before it changes state.

Managers in several processes may share a catalog: sources write under a lock
shared by every process and registries use compare-and-swap (use the PostgreSQL
registry across hosts), so a stale manager gets `SkillConflictError`; refresh and
retry.
