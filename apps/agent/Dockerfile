# Archangel in the cloud: the agent, serving the built panel. Built from the repo root, since it needs both apps.

FROM node:24-slim AS panel
WORKDIR /app/apps/panel
COPY apps/panel/package.json apps/panel/package-lock.json ./
RUN npm ci
COPY apps/panel ./
RUN npm run build

FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1
WORKDIR /app/apps/agent
COPY apps/agent/pyproject.toml apps/agent/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY apps/agent ./
RUN uv sync --frozen --no-dev
# The Google connector (Gmail and Calendar) runs as its own process, installed now (on the PATH, by the base image's
# UV_TOOL_BIN_DIR) and run as it is: through uvx, a start could resolve and install it all again (connectors.py).
RUN uv tool install workspace-mcp@2.1.0 && workspace-mcp --help > /dev/null
# The Roadmap page is this document, parsed on each request (agent/roadmap.py looks for it here).
COPY docs/roadmap.md /app/docs/roadmap.md
COPY --from=panel /app/apps/panel/dist /app/apps/panel/dist
# data/ is the volume: the store and its images outlive deploys.
CMD ["uv", "run", "--no-sync", "python", "-m", "agent"]
