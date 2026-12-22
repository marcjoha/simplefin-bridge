#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_common.sh
source "${SCRIPT_DIR}/_common.sh"

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <GCP_PROJECT_ID>" >&2
  echo "Optional env: REGION=europe-north2 SCHEDULER_REGION=europe-west1 ENABLED_SOURCES=<csv> GCS_BUCKET=<bucket> BUILD_BUCKET=<bucket> STALE_AFTER_HOURS=26 ALLOW_DIRTY=1" >&2
  exit 1
fi

PROJECT_ID="$1"
REGION="${REGION:-europe-north2}"
# Cloud Scheduler is not available in europe-north2; it can target Cloud Run jobs across regions.
SCHEDULER_REGION="${SCHEDULER_REGION:-europe-west1}"
ENABLED_SOURCES="${ENABLED_SOURCES:-}"
GCS_BUCKET="${GCS_BUCKET:-${PROJECT_ID}-simplefin-bridge-state}"
BUILD_BUCKET="${BUILD_BUCKET:-${PROJECT_ID}-simplefin-bridge-build}"
AR_REPO="${AR_REPO:-simplefin-bridge}"
SCHEDULE="${SCHEDULE:-0 1 * * *}"
# Hours without a successful sync before the API reports a source as stale; raise it if you
# lengthen SCHEDULE. Default 26 covers the 25-hour autumn DST day plus job runtime.
STALE_AFTER_HOURS="${STALE_AFTER_HOURS:-26}"

API_SERVICE="simplefin-bridge-api"
SYNC_JOB="simplefin-bridge-sync"
SCHEDULER_JOB="simplefin-bridge-sync-schedule"

API_SA="simplefin-api-sa@${PROJECT_ID}.iam.gserviceaccount.com"
SYNC_SA="simplefin-sync-sa@${PROJECT_ID}.iam.gserviceaccount.com"
SCHEDULER_SA="simplefin-scheduler-sa@${PROJECT_ID}.iam.gserviceaccount.com"
BUILD_SA="simplefin-build-sa@${PROJECT_ID}.iam.gserviceaccount.com"

if [[ ! "$STALE_AFTER_HOURS" =~ ^[1-9][0-9]*$ ]]; then
  echo "Error: STALE_AFTER_HOURS must be a positive integer." >&2
  exit 1
fi

cd "$REPO_ROOT"

# Refuse to deploy uncommitted code under a clean commit's tag (ALLOW_DIRTY=1 overrides).
TAG_SUFFIX=""
if [[ -n "$(git status --porcelain 2>/dev/null)" ]]; then
  if [[ "${ALLOW_DIRTY:-}" == "1" ]]; then
    TAG_SUFFIX="-dirty-$(date +%Y%m%d%H%M%S)"
  else
    echo "Error: uncommitted changes. Commit first, or set ALLOW_DIRTY=1 (tag gets -dirty-<timestamp>)." >&2
    exit 1
  fi
fi
TAG="$(git rev-parse --short HEAD)${TAG_SUFFIX}"
API_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/api:${TAG}"
SYNC_IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/sync:${TAG}"

parse_enabled_sources "$ENABLED_SOURCES"

# Fail fast (before the multi-minute build) if bootstrap/set-secrets ran with different sources.
echo "0/4 Checking Secret Manager credentials for: ${ENABLED_SOURCES_NORM}..."
for source in "${SOURCES[@]}"; do
  secret_name="simplefin-${source}-credentials"
  state="$(gcloud secrets versions describe latest \
    --secret="$secret_name" \
    --project="$PROJECT_ID" \
    --format='value(state)' \
    --quiet 2>/dev/null || true)"
  if [[ "$state" != "ENABLED" ]]; then
    echo "Error: secret '${secret_name}' has no enabled latest version." >&2
    echo "Run gcp-bootstrap.sh and set-secrets.sh with the same ENABLED_SOURCES (now: ${ENABLED_SOURCES_NORM})." >&2
    exit 1
  fi
done

SECRET_MOUNTS=""
for source in "${SOURCES[@]}"; do
  mount="/run/secrets/${source}/credentials.json=simplefin-${source}-credentials:latest"
  SECRET_MOUNTS="${SECRET_MOUNTS:+${SECRET_MOUNTS},}${mount}"
done

echo "1/4 Building & pushing API and Sync images in parallel ($TAG)..."
# Builds run as the dedicated build SA and stage source in our own bucket (see gcp-bootstrap.sh).
gcloud builds submit . \
  --config=cloudbuild.yaml \
  --region="$REGION" \
  --service-account="projects/${PROJECT_ID}/serviceAccounts/${BUILD_SA}" \
  --gcs-source-staging-dir="gs://${BUILD_BUCKET}/source" \
  --substitutions="_API_IMAGE=${API_IMAGE},_SYNC_IMAGE=${SYNC_IMAGE}" \
  --project="$PROJECT_ID" \
  --quiet

# Uses '^|^' as gcloud's custom env-var delimiter because ENABLED_SOURCES contains commas.
# --no-invoker-iam-check makes the API public without an allUsers IAM binding, which
# Domain Restricted Sharing org policies reject.
echo "2/4 Deploying public SimpleFIN API Cloud Run Service ($API_SERVICE)..."
gcloud run deploy "$API_SERVICE" \
  --image="$API_IMAGE" \
  --region="$REGION" \
  --service-account="$API_SA" \
  --no-invoker-iam-check \
  --memory=256Mi \
  --cpu=1 \
  --min-instances=0 \
  --max-instances=2 \
  --set-env-vars="^|^STATE_BACKEND=gcs|GCS_BUCKET=${GCS_BUCKET}|ENABLED_SOURCES=${ENABLED_SOURCES_NORM}|STALE_AFTER_HOURS=${STALE_AFTER_HOURS}" \
  --project="$PROJECT_ID" \
  --quiet

API_URL="$(gcloud run services describe "$API_SERVICE" --region="$REGION" --project="$PROJECT_ID" --format='value(status.url)' --quiet)"

echo "3/4 Deploying private Source Sync Cloud Run Job ($SYNC_JOB)..."
gcloud run jobs deploy "$SYNC_JOB" \
  --image="$SYNC_IMAGE" \
  --region="$REGION" \
  --service-account="$SYNC_SA" \
  --memory=2Gi \
  --cpu=1 \
  --task-timeout=5m \
  --max-retries=0 \
  --set-env-vars="^|^STATE_BACKEND=gcs|GCS_BUCKET=${GCS_BUCKET}|SOURCE_MODE=live|ENABLED_SOURCES=${ENABLED_SOURCES_NORM}|SECRETS_DIR=/run/secrets" \
  --set-secrets="$SECRET_MOUNTS" \
  --project="$PROJECT_ID" \
  --quiet

echo "4/4 Binding Scheduler IAM & configuring Cloud Scheduler ($SCHEDULE Europe/Stockholm, location $SCHEDULER_REGION)..."
gcloud run jobs add-iam-policy-binding "$SYNC_JOB" \
  --region="$REGION" \
  --member="serviceAccount:${SCHEDULER_SA}" \
  --role="roles/run.invoker" \
  --project="$PROJECT_ID" \
  --quiet

JOB_RUN_URI="https://run.googleapis.com/v2/projects/${PROJECT_ID}/locations/${REGION}/jobs/${SYNC_JOB}:run"
SCHEDULER_ACTION=update
if ! gcloud scheduler jobs describe "$SCHEDULER_JOB" --location="$SCHEDULER_REGION" --project="$PROJECT_ID" --quiet >/dev/null 2>&1; then
  SCHEDULER_ACTION=create
fi
gcloud scheduler jobs "$SCHEDULER_ACTION" http "$SCHEDULER_JOB" \
  --location="$SCHEDULER_REGION" \
  --schedule="$SCHEDULE" \
  --time-zone="Europe/Stockholm" \
  --http-method=POST \
  --uri="$JOB_RUN_URI" \
  --oauth-service-account-email="$SCHEDULER_SA" \
  --max-retry-attempts=0 \
  --project="$PROJECT_ID" \
  --quiet

echo ""
echo "Deployment complete."
echo "  Bridge API URL: $API_URL"
echo ""
echo "Next steps:"
echo "  1. Run one manual sync:"
echo "     gcloud run jobs execute $SYNC_JOB --region=$REGION --project=$PROJECT_ID --wait"
echo "  2. Generate a one-time ZeroSum Setup Token from your own terminal (never via the job):"
echo "     STATE_BACKEND=gcs GCS_BUCKET=$GCS_BUCKET PYTHONPATH=src .venv/bin/python -m simplefin_bridge.cli create-token --base-url $API_URL"
