# syntax=docker/dockerfile:1
# Build:  podman build -t agskillmanager:3.0.0 -f Containerfile .
# Run:    podman run --rm agskillmanager:3.0.0
# Tests:  podman build --target test -t agskillmanager-test -f Containerfile .

ARG PYTHON_IMAGE=docker.io/library/python:3.14-slim-trixie@sha256:080b4f1282edb604b21e61dfca35d1d215ed6cd1c17de27ccfc34e6fadc4ee49
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.6@sha256:8b7774a14bb3abde914fda03efcb83f1f7e9163124e5c13e7fb4cc825293f5fa

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE} AS base
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /src

# The full development environment, pinned by uv.lock. The heavy local-model group is
# excluded, exactly as in CI.
FROM base AS test
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --all-extras --all-groups --no-group models --no-install-project
COPY . .
RUN uv sync --locked --all-extras --all-groups --no-group models
CMD ["uv", "run", "--no-sync", "pytest", "-p", "no:cacheprovider", "-m", "not live", "--cov"]

FROM base AS build
COPY . .
RUN uv build --wheel --out-dir /dist

# Runtime image: only the core wheel and its runtime dependencies, run as a non-root user.
FROM ${PYTHON_IMAGE} AS runtime
COPY --from=uv /uv /usr/local/bin/uv
COPY --from=build /dist/*.whl /tmp/
RUN uv venv /opt/venv \
    && uv pip install --python /opt/venv/bin/python --no-cache /tmp/*.whl \
    && rm -f /tmp/*.whl /usr/local/bin/uv \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin agsm
COPY --chown=agsm:agsm agskillmanager-skills/skills /app/skills
COPY --chown=agsm:agsm examples/custom_framework.py /app/examples/custom_framework.py
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER agsm
WORKDIR /app
CMD ["python", "/app/skills/agskillmanager/scripts/verify_setup.py"]
