# Two images. Build context: lab/ (for the workspace uv.lock).
#   tools   the MCP tool server and the egress proxy. No model provider, no model key.
#   runner  one agent run (`agent`): the same code plus the model providers' SDKs.
# Base images are pinned by digest, the same ones as the sandbox's (ADR 011).
FROM ghcr.io/astral-sh/uv:0.12.3@sha256:2d890623d310b57771ce840f0da5eed5fc6d657da05ffaa45d82797b53fa3abc AS uv

FROM python:3.12-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df AS base
COPY --from=uv /uv /usr/local/bin/uv

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH

WORKDIR /lab
COPY pyproject.toml uv.lock .python-version ./
# uv needs every workspace member's manifest to read the lock; the sandbox itself isn't installed.
COPY sandbox/pyproject.toml sandbox/
COPY synth/ synth/
COPY agents/ agents/
RUN cd agents && uv sync --locked --no-dev --no-editable \
    && useradd --system --no-create-home agents
ENTRYPOINT ["python", "-m", "safepay_agents"]

FROM base AS runner
RUN cd agents && uv sync --locked --no-dev --no-editable --extra models
USER agents
CMD ["agent"]

FROM base AS tools
USER agents
EXPOSE 8080
CMD ["serve", "--transport", "http", "--host", "0.0.0.0"]
