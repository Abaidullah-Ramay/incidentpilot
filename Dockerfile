# IncidentPilot image: API by default; the same image runs the seed job and the Streamlit UI (see compose.yaml).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv

COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /usr/local/bin/uv

WORKDIR /app

# Dependencies first (cached layer), then the project itself.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --extra ui --no-install-project

COPY src ./src
COPY ui ./ui
COPY data ./data
COPY reports ./reports
RUN uv sync --frozen --no-dev --extra ui

# Runtime state lives in /app/.runtime (a named volume in compose); owned by the non-root user so the
# volume inherits the ownership on first use.
RUN useradd --system --uid 10001 --no-create-home incidentpilot \
    && mkdir -p /app/.runtime && chown 10001 /app/.runtime
USER 10001

ENV PATH="/app/.venv/bin:${PATH}" \
    INCIDENTPILOT_API_HOST=0.0.0.0 \
    INCIDENTPILOT_UI_HOST=0.0.0.0 \
    INCIDENTPILOT_API_PORT=8105 \
    INCIDENTPILOT_UI_PORT=8505

EXPOSE 8105 8505

# Liveness only; compose.yaml checks /readyz (dataset matches the committed manifest) for readiness.
HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8105/healthz', timeout=3).status == 200 else 1)"]

CMD ["incidentpilot", "api"]
