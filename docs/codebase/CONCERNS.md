# Codebase concerns

## Top risks

| Priority | Concern | Action |
|---|---|---|
| High for shared deployments | The catalog does not enforce per-tenant access. Tenant scoping applies to review feedback, not to the app's entire catalog. | Authenticate callers and authorize catalog operations in the application. |
| High for approvals that must survive restart | The default feedback and XAI stores are in memory. | Inject durable stores and test restart and recovery behavior. |
| Medium for multi-store deployments | Compensation can fail after part of a write succeeds. | Alert on `SkillRollbackError`; repair the backend and reconcile before retrying. |

These are deployment responsibilities and design trade-offs, not claims about
the security of a particular deployment.

## Technical debt

The manager coordinates source ownership, governance, compensation, retrieval
and lifecycle in one module, so changes to a shared helper can affect several
operations. Prefer focused regression tests and avoid moving code solely to
reduce file size. The source inventory found no TODO/FIXME/HACK markers in
tracked Python library, example or utility code at the time of this review.

## Security concerns

The manager passes review text to generators only through validated,
tenant-scoped feedback, not the parent Skill's review fields. Approval
verification checks the reviewer's identity label and reason against the
recorded event. Neither control authenticates the reviewer. The model demo's
local NLI adapter can execute bundled model code; use trusted model directories.
Public dependency advisories and deployed controls were not verified in this
source review.

## Performance and scaling concerns

The filesystem source enumerates documents under a directory lock when it
finds a Skill for a mutation. It caches unchanged entries, but the scan and
lock still matter as the directory grows. Measure with representative catalogs
before choosing between filesystem and PostgreSQL. Dependency resolution and
MCP concurrency have explicit bounds; keep those bounds when adapting them.

## Fragile and high-churn areas

A 90-day history scan identified `api.py` as the most frequently changed source
file. Discovery, PostgreSQL and filesystem sources also appeared among the
most-changed files. Use the existing governance, storage contracts and
rollback suites when editing these paths.

## Owner questions

No product or architecture decision is required to apply the fixes here.
Deployment-specific authorization, retention and threat assumptions remain
outside the repository and should be verified before hosting a shared catalog.

## Evidence

- [Security guidance](../security.md) and [governance contract](../guide/governance.md)
- [Storage and compensation guidance](../guide/storage.md)
- [Local-model loader](https://github.com/smuniharish/agskillmanager/blob/master/examples/_local_models.py)
- Repository history: `git log --since="90 days ago" --name-only --format=`
