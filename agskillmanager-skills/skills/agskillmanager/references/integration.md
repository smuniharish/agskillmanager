# Integrations

Core needs no agent framework. Feed `"\n".join(bundle.instructions)` to the
framework's instruction boundary. Resolve tools through the application's MCP runtime.

Install `[langchain]` for `XStructuredSkillGenerator` and `LangChainEmbeddingModel`,
`[postgres]` for psycopg storage, `[otel]` for the OTel sink, or `[all]`.
Each adapter takes one config object: `XStructuredSkillGeneratorConfig`,
`LangChainEmbeddingConfig`, `PostgresSkillSourceConfig`,
`PostgresSkillRegistryConfig` and `OpenTelemetrySinkConfig`.
Construct feedback-manager, `MCPRuntime(RuntimeConfig(...))`,
`RefreshEngine(RefreshEngineConfig(...))` and `XAIRuntime` with all required
custom stores/policies/plugins, then inject them unchanged through `SkillManagerSetup`.
