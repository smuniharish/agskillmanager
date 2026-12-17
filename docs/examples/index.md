# Examples

```console
uv sync --locked --all-extras --all-groups
uv run --no-sync python examples/quickstart.py
uv run --no-sync pytest tests/examples -m "not live"
```

Sources: [examples/](https://github.com/smuniharish/agskillmanager/tree/master/examples).

## Offline workflows

| Script | Demonstrates |
|---|---|
| `quickstart.py` | Registration, discovery and dependency bundles |
| `filesystem_source.py` | Multiple sources with limits, a persisted review queue, reload and removal |
| `approval_workflow.py` | Review queue, rejection, regeneration, approval binding and lineage |
| `semantic_discovery.py` | Custom RetrievalLoom embedding model and reranker |
| `langchain_embeddings.py` | `LangChainEmbeddingModel` with local embeddings |
| `custom_framework.py` | Framework-free prompt handoff |
| `refresh.py` | External resource refresh and scheduling |
| `xai_decisions.py` | Collect and explain decisions |
| `customization_matrix.py` | Every `SkillManagerSetup` collaborator (including a custom `SkillValidator`), new limits such as `capability_concurrency` and `dependency_max_steps`, plus downstream config objects (RetrievalLoom `EngineSetup`, MCP capability filters, xstructured options, OTel counter) |
| `streamlit_catalog.py` | Register, generate, reject, regenerate and approve in a local UI |

The UI's synchronous entry point is a necessary Streamlit boundary. A serialized
async runner retains the review queue and feedback across reruns. This is a local
demo, not an authenticated or durable multi-user review service: pending and
approved YAML are written to the configured directory, but approval evidence is
kept in memory, so agent-approved Skills return to review after a restart.

## Model-backed examples

`llm_skill_generation.py`, `langgraph_agent.py` and `create_agent.py` read
`EXPLABS_API_KEY` or `OPENAI_API_KEY`. Set one key for the provider you intend
to use. Leave `OPENAI_BASE_URL` and `OPENAI_MODEL` unset to use that provider's
example defaults. To use a different OpenAI-compatible endpoint, set both
overrides and supply a key issued for that endpoint. Never send a provider's
key to an endpoint you don't trust. Export settings into the shell before
running and never commit a populated `.env`.
Tests execute all three with scripted chat models; live tests run when a key is present.

## Local-model discovery

`local_models_discovery.py` adds dense search with bge-m3, reranking with
bge-reranker-v2-m3 and claim checking with an NLI model (default
`UltraBERT-150M-nli`; set `NLI_MODEL` to another folder under `models/`). Custom
NLI architectures can execute Python bundled with the local model because the
loader uses `trust_remote_code`. Use only model directories you trust and have
reviewed.
Weights are read from `MODELS_DIR` (default `models/`, which is gitignored) and are
never downloaded:

```text
models/
  bge-m3/
  bge-reranker-v2-m3/
  UltraBERT-150M-nli/
```

```console
uv sync --group models
uv run --no-sync python examples/local_models_discovery.py
```

The live example test skips when the models or the `models` group are missing.

## Service-backed examples

Start local containers using Podman Desktop:

```console
podman run -d --name agskillmanager-pg -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=skill_manager -p 127.0.0.1:55432:5432 postgres:18-alpine
podman run -d --name agskillmanager-lgtm -p 127.0.0.1:14318:4318 -p 127.0.0.1:13000:3000 -p 127.0.0.1:13200:3200 -p 127.0.0.1:19090:9090 grafana/otel-lgtm
uv run --no-sync python examples/local_mcp_server.py
```

The database password is for an isolated local test container only.
In another shell set:

| Variable | Local value | Example |
|---|---|---|
| `SKILL_MANAGER_POSTGRES_DSN` | `postgresql://postgres:postgres@127.0.0.1:55432/skill_manager` | `postgres_catalog.py` |
| `SKILL_MANAGER_TEST_POSTGRES_DSN` | Same DSN | PostgreSQL contracts |
| `SKILL_MANAGER_MCP_URL` | `http://127.0.0.1:8765/mcp` | `mcp_capabilities.py` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `http://127.0.0.1:14318` | `otel_observability.py` |
| `SKILL_MANAGER_UI_SKILLS_DIR` | Application-owned directory | `streamlit_catalog.py` |

```console
uv run --no-sync pytest tests/examples -m live
uv run --no-sync streamlit run examples/streamlit_catalog.py
```

Check actual ingestion in Tempo/Prometheus, not just exporter exit codes.
Stop the server and named containers when finished.
