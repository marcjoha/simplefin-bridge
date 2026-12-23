# simplefin-bridge

A **SimpleFIN Protocol (v1.0)** bridge designed for Google Cloud Run (`europe-north2`) and budgeting apps like **ZeroSum**, shipping with **Avanza** (Playwright) and **Coinbase** (CDP ES256 JWT) sources. Each source is exposed as one total-balance account in SEK, emitting synthetic `Balance Adjustment (simplefin-bridge)` delta transactions (with `%` change, multi-day span, and running SEK total in `memo`, retained for 90 days) whenever a sync observes a balance change so tracking accounts update automatically.

## Architecture

To avoid hammering sources (especially Avanza 2FA logins) and keep credentials off the public internet, serving and scraping are split into two Cloud Run resources sharing a private Cloud Storage bucket (single-user deployment: every claimed Setup Token grants read access to all `ENABLED_SOURCES`, and auth state lives in `state/auth.json`):

- **Public Bridge API (`simplefin-bridge-api`, Cloud Run Service)**: Lightweight FastAPI container (`python:3.12-slim`, no Playwright, **no Secret Manager access**). Serves cached snapshots of the sources in `ENABLED_SOURCES` and handles single-use SimpleFIN token claiming.
  - `GET /healthz`
  - `GET /simplefin/info`
  - `POST /claim/{token}`
  - `GET /simplefin/accounts`
- **Private Source Sync (`simplefin-bridge-sync`, Cloud Run Job)**: Playwright + Python container triggered by Cloud Scheduler (`0 1 * * *`, `Europe/Stockholm`, `--max-retries=0`; hosted in `SCHEDULER_REGION`, default `europe-west1`, since Cloud Scheduler is not available in `europe-north2`). Mounts Secret Manager credentials as read-only files under `/run/secrets/<source>/credentials.json`.
- **Anti-hammering guards**:
  - Syncing runs only via Cloud Scheduler once daily at 01:00 (`--max-retries=0`), never on public API requests.
  - Auth-only circuit breaker: an **auth failure** (bad credentials, HTTP 401/403, 2FA not reached) pauses syncing immediately until `reset-circuit` is run. **Transient failures** (timeouts, 5xx, parse errors) keep the cached balance intact, surface a short message in SimpleFIN `errors`, and retry on the next scheduled run. If no sync has succeeded for `STALE_AFTER_HOURS` (default 26, covering a 25-hour DST fallback day plus job runtime), the API also reports the source as overdue, which catches job executions that die before writing state. Full error details stay in the job logs and GCS state.

### SimpleFIN Pairing Flow

```text
1. CLI create-token  ──► saves hash of one-time token in state/auth.json
                     ──► prints Base64(https://<api>/claim/<raw_token>)
2. Budgeting app     ──► decodes Setup Token and sends POST /claim/<raw_token>
3. Bridge API        ──► clears pending token, stores SHA-256 hash of random password
                     ──► returns plain-text Access URL: https://<user>:<pass>@<api>/simplefin
4. Budgeting app     ──► polls GET /simplefin/accounts with HTTP Basic Auth (<user>:<pass>)
```

### Codebase Layout

- `src/simplefin_bridge/api.py` — FastAPI app serving cached snapshots and `/claim/{token}` (imports only stdlib-only metadata, never `sync` or live provider modules; enforced by `tests/test_api.py`).
- `src/simplefin_bridge/auth.py` — Setup Token minting/claiming and Basic Auth verification against `state/auth.json`.
- `src/simplefin_bridge/cli.py` — Entry point for `sync`, `status`, `create-token`, `revoke-tokens`, `reset-circuit`, `set-baseline`, `list-sources`, and `prompt-secret`.
- `src/simplefin_bridge/sync.py` — Single-attempt sync loop and auth-only circuit breaker.
- `src/simplefin_bridge/sources/` — `Source` base class (`base.py`), dependency-free provider registry (`registry.py`), `avanza.py`, `coinbase.py`, `mock.py`, and generic lazy loader (`__init__.py`).
- `src/simplefin_bridge/models.py` — `SourceOrg`, `SourceState`, storage key helpers, and Stockholm time/SEK formatting (provider-agnostic).
- `src/simplefin_bridge/storage.py` — `StateStore` abstraction with local filesystem and GCS implementations.
- `src/simplefin_bridge/config.py` — Environment configuration and `KNOWN_SOURCES` validation.
- `scripts/` — Provider-agnostic GCP bootstrap (`gcp-bootstrap.sh`), secret upload (`set-secrets.sh`), deployment (`deploy.sh`), teardown (`gcp-teardown.sh`), and local headed check (`headed-sync.sh`).

## Local Development (Offline / Zero Source Calls)

Requires Python 3.12 or newer (the images run 3.12; ruff targets `py312`). By default, `SOURCE_MODE=mock` and `STATE_BACKEND=local` store state under `.local-state/` and never contact Avanza or Coinbase.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt

# Run tests and linter
.venv/bin/pytest -v
.venv/bin/ruff check src tests

# Local mock smoke test
PYTHONPATH=src .venv/bin/python -m simplefin_bridge.cli sync
PYTHONPATH=src .venv/bin/python -m simplefin_bridge.cli status
PYTHONPATH=src .venv/bin/python -m simplefin_bridge.cli create-token --base-url http://127.0.0.1:8080
PYTHONPATH=src .venv/bin/uvicorn --factory simplefin_bridge.api:create_app --port 8080
```

## Deploying to Google Cloud (`europe-north2`)

### 1. Bootstrap one-time GCP infrastructure

All scripts need Python 3.12+; they use `.venv` (see Local Development) when present. Run every script with the same `ENABLED_SOURCES` (default: all registered sources).

```bash
./scripts/gcp-bootstrap.sh <GCP_PROJECT_ID>
```

This enables the required APIs and creates:
- the Artifact Registry repository
- the private GCS state bucket and a private build-source bucket (`<GCP_PROJECT_ID>-simplefin-bridge-build`)
- four least-privilege service accounts (`simplefin-api-sa`, `simplefin-sync-sa`, `simplefin-scheduler-sa`, `simplefin-build-sa`)
- empty Secret Manager secrets (user-managed replication in `REGION`) for each source in `ENABLED_SOURCES`
- scoped IAM bindings (the only project-level one is `roles/logging.logWriter` for `simplefin-build-sa`)

IAM bindings are retried for up to a minute because newly created service accounts take a few seconds to propagate.

### 2. Prepare source credentials

**Avanza** needs your username, password and the TOTP seed (base32) of your two-factor login. When you set up two-factor login with an authenticator app in Avanza's settings, choose to show the code as text instead of scanning the QR code. That text is the seed. Add it to your phone's authenticator app as well, so you keep a working second factor.

> Storing the TOTP seed next to the password means anyone with access to that secret can log in to Avanza without your phone. Access is limited to `simplefin-sync-sa` and project owners.

Stored secret format (written by `set-secrets.sh`):

```json
{"username": "...", "password": "...", "totp_secret": "BASE32SEED"}
```

**Coinbase** needs a CDP Secret API key with **view** permission. When creating it, expand *Advanced Settings* and set the signature algorithm to **ECDSA**. The default, Ed25519, does not work with the `/v2` endpoints, and both `set-secrets.sh` and the sync job reject it. Either download the key as `cdp_api_key.json` (git-ignored; delete it after upload) or leave the file path blank in `set-secrets.sh` to enter the API key name and paste the EC private key PEM directly.

### 3. Populate Secret Manager credentials
Run the upload helper (masks secret input, validates both secrets with the same code the sync job uses, never writes secrets to disk or shell history). It needs the `.venv` from Local Development:

```bash
./scripts/set-secrets.sh <GCP_PROJECT_ID> all
# or a single source:
./scripts/set-secrets.sh <GCP_PROJECT_ID> avanza
./scripts/set-secrets.sh <GCP_PROJECT_ID> coinbase
```

Every source in `ENABLED_SOURCES` needs an enabled secret version before deploying; the job mounts `:latest`, and `deploy.sh` checks this before building.

### 4. Build and deploy Cloud Run Service, Job & Scheduler
Commit first. `deploy.sh` builds both images in parallel via Cloud Build, tags them with the git commit, and refuses to deploy uncommitted changes unless you set `ALLOW_DIRTY=1` (which adds a `-dirty-<timestamp>` suffix).

```bash
./scripts/deploy.sh <GCP_PROJECT_ID>
```

> **Cloud Build identity:** builds run as `simplefin-build-sa` (Artifact Registry writer on the repo, reader on the build-source bucket, log writer) and stage source in the build-source bucket. They don't depend on the Compute Engine default service account or the US-located `<GCP_PROJECT_ID>_cloudbuild` bucket, so org policies restricting default service account grants or resource locations don't block them. Build logs go to Cloud Logging only.

> **Public access:** the API is deployed with `--no-invoker-iam-check` instead of an `allUsers` invoker binding, so it stays reachable in organizations that enforce Domain Restricted Sharing. Authentication is handled by the SimpleFIN Basic Auth credentials.

### 5. Initial sync & pairing with ZeroSum
1. *(Optional, recommended for existing tracking accounts)* Because SimpleFIN is read-only, the bridge cannot read your current ledger balance in ZeroSum. If you are linking to existing tracking accounts (or want a brand-new `0,00 kr` account to auto-populate on first sync), seed each source's starting balance before syncing so the first sync emits a catch-up `Balance Adjustment` transaction (skip this if you prefer to click **Reconcile** once in ZeroSum):
   ```bash
   STATE_BACKEND=gcs GCS_BUCKET=<GCP_PROJECT_ID>-simplefin-bridge-state \
     PYTHONPATH=src .venv/bin/python -m simplefin_bridge.cli set-baseline --source avanza --balance <CURRENT_ZEROSUM_BALANCE>
   STATE_BACKEND=gcs GCS_BUCKET=<GCP_PROJECT_ID>-simplefin-bridge-state \
     PYTHONPATH=src .venv/bin/python -m simplefin_bridge.cli set-baseline --source coinbase --balance <CURRENT_ZEROSUM_BALANCE>
   ```
   *(Pass `0` for a brand-new empty tracking account.)*
2. Trigger one manual sync:
   ```bash
   gcloud run jobs execute simplefin-bridge-sync --region=europe-north2 --project=<GCP_PROJECT_ID> --wait
   ```
3. Mint a one-time SimpleFIN Setup Token (valid 15 minutes) **from your own terminal**. The command refuses to run inside the Cloud Run Job, where the token would end up in Cloud Logging. Prerequisites: `gcloud auth application-default login`, and object access on the bucket for your user (project owners have it; otherwise grant `roles/storage.objectUser` on the bucket).
   ```bash
   STATE_BACKEND=gcs GCS_BUCKET=<GCP_PROJECT_ID>-simplefin-bridge-state \
     PYTHONPATH=src .venv/bin/python -m simplefin_bridge.cli create-token --base-url <API_URL>
   ```
4. In ZeroSum, go to **Bank Sync → Your own provider / Connect SimpleFIN**, paste the Setup Token, and link each account. If you skipped step 1, run a one-time **Reconcile** on each tracking account to match the bridge's baseline; subsequent daily syncs post automatic `Balance Adjustment` delta transactions.

### Operations
- **Circuit breaker tripped:** fix the cause (for example, update credentials with `set-secrets.sh`), then reset and trigger a sync:
  ```bash
  gcloud run jobs execute simplefin-bridge-sync --region=europe-north2 --project=<GCP_PROJECT_ID> --args=reset-circuit,--source=avanza --wait
  gcloud run jobs execute simplefin-bridge-sync --region=europe-north2 --project=<GCP_PROJECT_ID> --wait
  ```
- **Verify a browser-based source visually** (user-run only; makes one real login, writes no GCS state; if the source uses TOTP 2FA, wait at least 30s afterward before triggering another sync so the code rotates): first install Chromium locally (`.venv/bin/playwright install chromium`), then:
  ```bash
  ./scripts/headed-sync.sh <GCP_PROJECT_ID> avanza
  ```
- Revoke all active SimpleFIN access credentials:
  ```bash
  gcloud run jobs execute simplefin-bridge-sync --region=europe-north2 --project=<GCP_PROJECT_ID> --args=revoke-tokens --wait
  ```
- **Teardown all deployed GCP assets** (removes Scheduler job, Cloud Run service and job, Artifact Registry repo, GCS state and build-source buckets, secrets, the build SA's project-level log writer binding, and service accounts; leaves enabled APIs untouched):
  ```bash
  ./scripts/gcp-teardown.sh <GCP_PROJECT_ID>
  ```

## Configuration Reference

Runtime environment variables (`src/simplefin_bridge/config.py`):

| Variable | Default | Purpose |
|---|---|---|
| `STATE_BACKEND` | `local` | `local` or `gcs` |
| `LOCAL_STATE_DIR` | `.local-state` | State directory for `local` |
| `GCS_BUCKET` | — | Required for `gcs` |
| `SOURCE_MODE` | `mock` | `mock` or `live` |
| `ENABLED_SOURCES` | all registered sources | Sources to sync (job) and serve (API); must be in `SOURCE_SPECS` |
| `SECRETS_DIR` | `/run/secrets` | Root of mounted `<source>/credentials.json` files |
| `LOG_LEVEL` | `INFO` | Python log level |
| `STALE_AFTER_HOURS` | `26` | API reports a source as overdue after this many hours without a successful sync; raise it if you lengthen `SCHEDULE` |
| `HEADED` | — | `1` shows the browser for headed-capable sources; laptop use only, via `headed-sync.sh` |

Script-only variables: `REGION` (`europe-north2`), `SCHEDULER_REGION` (`europe-west1`), `GCS_BUCKET`, `BUILD_BUCKET`, `AR_REPO`, `SCHEDULE`, `STALE_AFTER_HOURS` and `ALLOW_DIRTY` (`deploy.sh`).

## Adding or Removing Sources

- **Remove a source**: set `ENABLED_SOURCES=avanza` (or `coinbase`) when running `gcp-bootstrap.sh` and `deploy.sh`. The API stops serving the removed source right away. Its state object stays in GCS, so re-enabling it restores the last snapshot. Its secret is not deleted.
- **Add a new source** (e.g. `nordnet`):
  1. Create `src/simplefin_bridge/sources/nordnet.py` subclassing `Source` (implementing `fetch_total() -> Decimal` in SEK, reading credentials from `secret_file`), and export `build_source(secret_file, *, headed=False) -> Source` and `prompt_secret() -> dict[str, Any]`. Raise `SourceAuthError` for credential problems and `SourceError` for everything else.
  2. Register it in one place: add a `SourceSpec` entry to `SOURCE_SPECS` in `src/simplefin_bridge/sources/registry.py`. `KNOWN_SOURCES`, mock defaults, CLI choices, and all `scripts/*.sh` pick it up automatically.
  3. Re-run `gcp-bootstrap.sh`, upload its secret (`./scripts/set-secrets.sh <GCP_PROJECT_ID> nordnet`), and deploy.
