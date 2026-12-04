# OpenTelemetry and agxai

OTel records operational lifecycle signals. agxai records the mandatory evidence
and provenance of every governed operation.

## OpenTelemetry

Install `agskillmanager[otel]`. Inject
`OpenTelemetrySkillObservabilitySink(OpenTelemetrySinkConfig(...))` through
`SkillManagerSetup(observability_sink=...)`, with explicit `tracer`/`meter` objects
or `tracer_provider`/`meter_provider`. Otherwise global providers are used.
Every event produces a zero-duration span and increments a counter
(`counter_name`, default `skill_manager.events`) with `event.name`.
`instrumentation_name` sets the tracer and meter scope.

Providers carry your sampling, resources, processors, readers and exporters.
`sink.aclose()` flushes injected providers; `owns_providers=True` shuts them down.
The manager never closes an injected sink.

The [OTel example](../examples/index.md#service-backed-examples) exports to Grafana
LGTM. Query Tempo for `service.name=agskillmanager-example` and Prometheus for
`skill_manager_events_total`.

## agxai evidence (mandatory)

Every governed operation records AGXAI evidence: `load_sources`/`refresh`,
`register_skill`, `generate_skill`, `approve_skill`, `reject_skill`,
`remove_skill`, `discover_skills` and `build_bundle`. Each records one evidence
item and one decision linked to it, with the operation name as the selected
action and the Skill's `skill_id`, `revision`, `content_digest` and lifecycle
state (or counts, for discovery and bundles) as metadata. Instruction text,
queries, reviewer reasons and source errors are never recorded.

```mermaid
sequenceDiagram
    participant C as Caller
    participant M as SkillManager
    participant X as XAIRuntime
    participant S as Stores
    C->>M: approve_skill(request)
    M->>X: join the caller's run, or start_run
    M->>X: record_evidence + record_decision
    alt recording fails
        M-->>C: SkillEvidenceError (nothing changed)
    else recorded
        M->>S: apply the change
        M->>X: finish_run(outcome)
        M-->>C: result
    end
```

The policy is strict:

- `xai_runtime` must use `FailureMode.STRICT` or `FailureMode.FAIL_CLOSED` and
  have at least one `XAIPlugin`; `FailureMode.FAIL_OPEN` or a runtime without
  plugins is refused by `SkillManagerSetup` with `ValueError`.
- If the run cannot start, or the evidence cannot be recorded, the operation is
  refused with `SkillEvidenceError` before anything changes; a retry is safe.
- If the run cannot be finished after the operation succeeded, `SkillEvidenceError`
  says the operation *was applied*; read the catalog rather than retrying blindly.
  When the operation itself failed, the finishing failure is noted on its error.
- A cancelled operation finishes its run as cancelled.

Without `xai_runtime`, the manager creates a strict runtime with an
`InMemorySkillEvidence` plugin and closes it on `aclose()`. That evidence is
**not durable**: it is bounded (`InMemorySkillEvidenceConfig(max_artifacts=...)`,
default 10,000; `dropped` counts discarded artifacts) and lost on restart. For
audit-grade provenance, inject an `XAIRuntime` whose plugins persist evidence;
an injected runtime stays open for its owner.

Operations join a run already active in the caller's context, otherwise each gets
its own run. `ExecutionContext.tenant_id` of approval and rejection requests
becomes the decision's tenant, and its `thread_id`/`run_id` are recorded as
`agent_thread_id`/`agent_run_id`. Use `with runtime.collect_runs() as runs:`
around operations, then
`await runtime.explain_decision(ExplanationRequest(decision_id=decision.id), run=run)`.

OTel sink failures are logged and retained in `observability_errors`; successful
business operations remain successful. Evidence failures are never swallowed.
