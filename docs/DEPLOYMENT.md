# Deployment and operations

**Status: not deployed anywhere.** Everything below was run locally on 2026-12-23 (macOS arm64, Docker 29.4). The project has no authentication. Run it on loopback or a private network only.

## Requirements

| | |
|---|---|
| Local (no containers) | uv ≥ 0.13 (tested 0.13.5); Python 3.12 is provisioned by uv from `.python-version` |
| Containers | Docker with Compose v2 |
| Live mode only | `ANTHROPIC_API_KEY` with access to `claude-opus-5-5`, and outbound HTTPS to `api.anthropic.com` |
| Ports | API 8105, UI 8505 (configurable) |
| Disk | About 20 MB for the seeded dataset and run history under the runtime directory |

## Option A: Docker Compose (recommended clean start)

```bash
docker compose up --build -d        # project name incidentpilot-05
docker compose ps                   # seed: Exited (0) · api: healthy · ui: healthy
open http://127.0.0.1:8505
docker compose down                 # keep the dataset/run volume
docker compose down -v              # also delete the volume (dataset is regenerated on next up)
```

The stack starts in this order:
1. **seed** (one-shot) generates the dataset into the `runtime` volume and verifies the content hash against `data/fixtures/dataset_manifest.json`. A mismatch fails the job, and the API does not start.
2. **api** starts only after seed succeeds. Its health check is `/readyz` (dataset matches the manifest, plus credentials in live mode), not just process liveness.
3. **ui** starts once the API is healthy. Its health check is Streamlit's `/_stcore/health`.

All three use one image (`python:3.12-slim`, non-root UID 10001, dependencies from `uv.lock` with `--frozen`). Ports are published on `127.0.0.1` only.

For live mode, put `INCIDENTPILOT_MODE=live` and `ANTHROPIC_API_KEY=…` in a `.env` next to `compose.yaml`. Compose passes them to the API container; they are never baked into the image (`.env` is in `.dockerignore`).

## Option B: local processes

```bash
uv sync --extra ui
uv run incidentpilot seed
uv run incidentpilot api            # terminal 1
uv run incidentpilot ui             # terminal 2
```

## Health and readiness

| Endpoint | Meaning | Healthy response |
|---|---|---|
| `GET /healthz` | Process is serving (liveness) | `200 {"status":"ok"}` |
| `GET /readyz` | Dataset present and matching the manifest; live credentials present if `mode=live` | `200 {"ready": true, …}`, otherwise `503` with per-check details |
| `GET /meta` | Mode, model, limits, dataset version and hash | Shown in the UI header |

## Operating notes

- **Capacity.** `INCIDENTPILOT_MAX_CONCURRENT_INVESTIGATIONS` (default 2) worker slots. Extra starts get `429 {"error":{"code":"capacity"}}`, and the UI shows the message.
- **Idempotency.** Send `Idempotency-Key: <token>` with `POST /investigations`. A replay returns the original run with HTTP 200.
- **Restarts.** Runs execute in-process. On startup, any run still `queued`/`running` is marked `failed` with the error `interrupted by server restart`. Restarting the API therefore never leaves phantom "running" runs, but in-flight work is lost.
- **Cost control (live).** Per run: the tool budget, a 180 s deadline, a 400k-token cap and a $1.00 estimated-cost cap. Per evaluation: `--max-cost`. Each run records token usage, estimated cost and the model that served it.
- **Logs and events.** Run events are stored in `runs.sqlite` after redaction. No hosted tracing is configured or sent.
- **Data reset.** Delete the runtime directory (`.runtime/` locally, or `docker compose down -v`) and re-seed. Generation is deterministic.

## Upgrades and rollback

- Dependencies are pinned in `uv.lock`. To upgrade: `uv lock --upgrade-package <name>`, then run the full check suite (ruff, mypy, pytest, fixture eval). The CI workflow compares fixture metrics with the committed reports, so a behaviour change cannot slip through unnoticed.
- **Rollback (containers):**
  1. Check out the previous commit.
  2. Run `docker compose up --build -d`.
  3. The runtime volume is compatible as long as `DATASET_VERSION` is unchanged. If the dataset version changed, run `docker compose down -v` first.
- **Rollback (live configuration):** set `INCIDENTPILOT_MODE=fixture` and restart the API. No data migration is involved.

## Before any public deployment

Do not expose this as-is. At minimum, add:
- authentication and per-user rate limits in front of `POST /investigations`;
- a durable job queue in place of the in-process pool;
- a shared database for runs, so idempotency holds across instances;
- secrets from a secret manager;
- an egress allowlist limited to the model provider.
