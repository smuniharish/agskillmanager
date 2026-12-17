# Installation

Python 3.12 through 3.14 are tested.

```console
pip install agskillmanager
pip install "agskillmanager[langchain]"
pip install "agskillmanager[postgres,otel]"
pip install "agskillmanager[all]"
```

| Extra | Included |
|---|---|
| `langchain` | LangChain Core, xstructured generation, LangChain embedding adapter |
| `postgres` | psycopg binary driver and async pool |
| `otel` | OpenTelemetry API and SDK |
| `all` | Every extra above |

Model providers, agent frameworks and telemetry exporters are application choices.
The repository's `examples` group installs the libraries used by its examples.

```console
git clone https://github.com/smuniharish/agskillmanager.git
cd agskillmanager
uv sync --locked --all-extras --all-groups
uv run --no-sync python examples/quickstart.py
```

## Container image

The repository's multi-stage `Containerfile` builds the core wheel and installs it
into a slim Python 3.14 runtime image that runs as the non-root user `agsm`
(UID 10001). Its default command runs the Agent Skill's `verify_setup.py`, which
registers a Skill, builds a bundle and prints `{"ok": true, "version": "3.0.1"}`:

```console
podman build -t agskillmanager:3.0.1 -f Containerfile .
podman run --rm agskillmanager:3.0.1
podman run --rm agskillmanager:3.0.1 python /app/examples/custom_framework.py
```

The image contains no optional extras, credentials or network services; derive
your own image to add extras. The `test` stage installs the locked development
environment without the local-model group. To run the tests without a PostgreSQL
service or the full coverage gate:

```console
podman build --target test -t agskillmanager-test -f Containerfile .
podman run --rm agskillmanager-test uv run --no-sync pytest -p no:cacheprovider -m "not live"
```

For the full coverage check, provide a disposable PostgreSQL database as
described in the [development guide](../development/index.md).

Upgrading from an earlier release? See [Migrating to 3.0](migration.md).