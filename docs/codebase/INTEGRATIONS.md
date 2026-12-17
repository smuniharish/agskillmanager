# External integrations

## Integration inventory

| Integration | Purpose | Connection and authorization |
|---|---|---|
| Feedback Manager | Review evidence and regeneration feedback | In-process runtime; caller selects persistent store and supplies tenant/reviewer context |
| RetrievalLoom | Keyword, sparse and optional semantic discovery | In-process by default; injection controls stores, retrieval policy and model access |
| MCP Capability Router | Finds capabilities for a bundle | Caller configures servers, transport and credentials on the runtime |
| Refresh Engine | Refreshes resources or schedules runs | Caller supplies source and operation; those collaborators own remote access |
| AGXAI | Required governance evidence | In-process runtime; plugins determine where evidence goes and how it is protected |
| PostgreSQL | Optional source and registry persistence | Caller-supplied psycopg pool, with application-managed credentials and TLS |
| LangChain and xstructured | Optional model-based generation and embeddings | Caller supplies the runnable or embeddings adapter and owns the provider client |
| OpenTelemetry | Optional spans and counters | Tracer and meter providers determine export, including authentication |

## Data stores

The registry, review store and evidence plugin default to in-memory storage.
Filesystem YAML and PostgreSQL are supported persistence choices; PostgreSQL
can also serve as the registry. The review and evidence stores are configured
separately. Persisting the catalog alone cannot preserve approvals across
restarts. The library has no standalone message broker or application gateway.

## Secrets and credentials handling

Core configuration accepts collaborator objects, not a local secrets file.
The [example environment template](https://github.com/smuniharish/agskillmanager/blob/master/.env.example) leaves model keys and
endpoint overrides unset; its database credentials are disposable local
examples. The manual live workflow reads provisioned GitHub secrets. End-user
credential storage, rotation and reviewer authentication are application
responsibilities. Never place secrets in Skill content or reviewer free text.

## Reliability and failure behavior

Backends own their timeouts, retry and resilience policies. The manager bounds
capability resolution concurrency and compensates conditional mutations rather
than assuming a distributed transaction. Source failures are isolated;
mandatory evidence failures are surfaced. Exception text from injected
components is sanitized at the public boundary.

## Observability for integrations

Operational events record lifecycle signals; AGXAI records governed decisions.
The OpenTelemetry adapter exports spans and counters through the configured
providers. The default keeps evidence in memory and does not export telemetry.
Use durable evidence plugins and real telemetry providers for production.

## Evidence

- [Runtime customization matrix](../integrations/customization.md)
  and [manager setup](https://github.com/smuniharish/agskillmanager/blob/master/src/skill_manager/config.py)
- [Observability and evidence](../integrations/observability.md) and [storage contracts](../guide/storage.md)
- [Manual live workflow](https://github.com/smuniharish/agskillmanager/blob/master/.github/workflows/live.yml)
  and [model client example](https://github.com/smuniharish/agskillmanager/blob/master/examples/_shared.py)
