# AGENTS.md

Project-level instructions for AI coding agents working in `simplefin-bridge`.

## Project Overview

`simplefin-bridge` is a Python (FastAPI + Playwright) SimpleFIN v1.0 bridge deployed on Google Cloud Run (`europe-north2`) as two decoupled components:
- **Public API (`Dockerfile.api`, `src/simplefin_bridge/api.py`)**: Serves `/healthz`, `/simplefin/info`, `/claim/{token}`, and `/simplefin/accounts` from cached snapshots in GCS, filtered to `ENABLED_SOURCES`, and reports sources with no successful sync within `STALE_AFTER_HOURS` as overdue. Deployed with `--no-invoker-iam-check` (no `allUsers` binding). Must NEVER have Playwright or source Secret Manager access, and must never import `sync` or live provider modules (its image only installs `requirements-api.txt`; only stdlib-only `sources/registry.py` metadata may be imported, enforced by a test).
- **Private Sync Job (`Dockerfile.sync`, `src/simplefin_bridge/cli.py`, `src/simplefin_bridge/sync.py`)**: Triggered by Cloud Scheduler (`0 0,6,12,18 * * *`, `Europe/Stockholm`, in `SCHEDULER_REGION`, default `europe-west1`, because Cloud Scheduler is unavailable in `europe-north2`), mounts Secret Manager JSON credentials at `/run/secrets/<source>/credentials.json`, and updates GCS snapshots guarded by an auth-only circuit breaker (auth errors open it immediately; transient errors report `last_error` and retry on the next scheduled run).
- **Build**: `scripts/deploy.sh` runs Cloud Build (`cloudbuild.yaml`) as the dedicated `simplefin-build-sa`, staging source in the private `<project>-simplefin-bridge-build` bucket; never rely on the Compute Engine default service account or the shared `<project>_cloudbuild` bucket.

## Key Paths

- `src/simplefin_bridge/sources/` — `Source` interface (`base.py`), dependency-free `SOURCE_SPECS` registry (`registry.py` — the single place to register providers), `avanza.py` (login/scrape flow is proven; do not restructure), `coinbase.py`, `mock.py`, and generic lazy loader (`__init__.py`).
- `src/simplefin_bridge/config.py` — Env config and `KNOWN_SOURCES` (derived from `sources/registry.py`; dependency-free so the API can import it).
- `src/simplefin_bridge/models.py` — `SourceOrg`, `SourceState` (persists `org` on sync; provider-agnostic), storage keys, and Stockholm-time formatting.
- `src/simplefin_bridge/storage.py` — `StateStore` interface, `LocalFileStateStore`, `GCSStateStore`, `read_source_state`.
- `src/simplefin_bridge/auth.py` — Single-use Setup Token claiming and `SHA-256`-hashed Basic Auth credentials stored in `state/auth.json`.
- `scripts/` — Provider-agnostic `gcp-bootstrap.sh`, `set-secrets.sh`, `deploy.sh`, `gcp-teardown.sh`, `_common.sh`, and `headed-sync.sh` (user-run only).
- `tests/` — Offline `pytest` suite (`SOURCE_MODE=mock`, `STATE_BACKEND=local`).

## Commands

- Test: `.venv/bin/pytest -v`
- Lint: `.venv/bin/ruff check src tests`
- Check shell scripts: `bash -n scripts/*.sh`

## Working Guidelines

- **Never make live requests to Avanza or Coinbase during development or tests.** Keep `SOURCE_MODE=mock` and `STATE_BACKEND=local` as defaults. `scripts/headed-sync.sh` is the one exception: it is run by the user only, never by an agent.
- **Never commit or log secrets, tokens, TOTP codes, credentials, or `.env` files.** Source secrets must only be loaded from mounted files (`SECRETS_DIR/<source>/credentials.json`). `create-token` prints the setup token to the user's local terminal only and refuses to run in Cloud Run.
- Python: images run 3.12 and ruff targets `py312`; local venvs may be newer. Don't use 3.13+ only features.
- Keep implementations minimal and direct; avoid dead code and unnecessary abstractions.
- **Keep `scripts/gcp-teardown.sh` in sync with all deployed GCP infrastructure.** Every GCP resource, secret, service account, project-level IAM binding, or scheduled job created or configured by `scripts/gcp-bootstrap.sh`, `scripts/deploy.sh`, or any new infra script MUST be mapped for clean deletion in `scripts/gcp-teardown.sh`. Leave project-wide enabled APIs untouched so teardown remains safe on shared projects.
- Keep `README.md` and `AGENTS.md` aligned with actual scripts, endpoints, and architecture.
