#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_common.sh
source "${SCRIPT_DIR}/_common.sh"

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <GCP_PROJECT_ID>" >&2
  echo "Optional env: REGION=europe-north2 ENABLED_SOURCES=<csv> GCS_BUCKET=<bucket> BUILD_BUCKET=<bucket>" >&2
  exit 1
fi

PROJECT_ID="$1"
REGION="${REGION:-europe-north2}"
ENABLED_SOURCES="${ENABLED_SOURCES:-}"
GCS_BUCKET="${GCS_BUCKET:-${PROJECT_ID}-simplefin-bridge-state}"
BUILD_BUCKET="${BUILD_BUCKET:-${PROJECT_ID}-simplefin-bridge-build}"
AR_REPO="${AR_REPO:-simplefin-bridge}"

API_SA_NAME="simplefin-api-sa"
SYNC_SA_NAME="simplefin-sync-sa"
SCHEDULER_SA_NAME="simplefin-scheduler-sa"
BUILD_SA_NAME="simplefin-build-sa"

API_SA="${API_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
SYNC_SA="${SYNC_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
BUILD_SA="${BUILD_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

parse_enabled_sources "$ENABLED_SOURCES"

echo "Bootstrapping GCP project '$PROJECT_ID' in '$REGION' (sources: $ENABLED_SOURCES_NORM)"

echo "1/7 Enabling required Google Cloud APIs..."
gcloud services enable \
  iam.googleapis.com \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  secretmanager.googleapis.com \
  cloudscheduler.googleapis.com \
  storage.googleapis.com \
  logging.googleapis.com \
  --project="$PROJECT_ID" \
  --quiet

echo "2/7 Creating Artifact Registry Docker repository '$AR_REPO'..."
if ! gcloud artifacts repositories describe "$AR_REPO" --location="$REGION" --project="$PROJECT_ID" --quiet >/dev/null 2>&1; then
  gcloud artifacts repositories create "$AR_REPO" \
    --location="$REGION" \
    --repository-format=docker \
    --description="Container images for simplefin-bridge" \
    --project="$PROJECT_ID" \
    --quiet
fi

echo "3/7 Creating private GCS buckets (state 'gs://${GCS_BUCKET}', build source 'gs://${BUILD_BUCKET}')..."
ensure_bucket() {
  local bucket="$1"
  if ! gcloud storage buckets describe "gs://${bucket}" --project="$PROJECT_ID" --quiet >/dev/null 2>&1; then
    gcloud storage buckets create "gs://${bucket}" \
      --location="$REGION" \
      --uniform-bucket-level-access \
      --public-access-prevention \
      --project="$PROJECT_ID" \
      --quiet
  fi
}

ensure_bucket "$GCS_BUCKET"
# Own staging bucket for Cloud Build source uploads, so builds never depend on the shared
# (US-located) <project>_cloudbuild bucket or on the Compute Engine default service account.
ensure_bucket "$BUILD_BUCKET"

echo "4/7 Creating dedicated least-privilege service accounts..."
ensure_sa() {
  local sa_name="$1"
  local display_name="$2"
  local sa_email="${sa_name}@${PROJECT_ID}.iam.gserviceaccount.com"
  if ! gcloud iam service-accounts describe "$sa_email" --project="$PROJECT_ID" --quiet >/dev/null 2>&1; then
    gcloud iam service-accounts create "$sa_name" \
      --display-name="$display_name" \
      --project="$PROJECT_ID" \
      --quiet
  fi
}

ensure_sa "$API_SA_NAME" "SimpleFIN Bridge API (public, no source secrets)"
ensure_sa "$SYNC_SA_NAME" "SimpleFIN Bridge Sync Job (private source worker)"
ensure_sa "$SCHEDULER_SA_NAME" "SimpleFIN Bridge Cloud Scheduler Invoker"
ensure_sa "$BUILD_SA_NAME" "SimpleFIN Bridge Cloud Build (image builder)"

# IAM bindings below are retried: freshly created service accounts can take a few seconds
# before IAM accepts them as members.
echo "5/7 Granting state-bucket IAM (roles/storage.objectUser)..."
for sa in "$API_SA" "$SYNC_SA"; do
  retry gcloud storage buckets add-iam-policy-binding "gs://${GCS_BUCKET}" \
    --member="serviceAccount:${sa}" \
    --role="roles/storage.objectUser" \
    --project="$PROJECT_ID" \
    --quiet >/dev/null
done

echo "6/7 Granting Cloud Build SA IAM (repo writer, build-bucket reader, log writer)..."
retry gcloud artifacts repositories add-iam-policy-binding "$AR_REPO" \
  --location="$REGION" \
  --member="serviceAccount:${BUILD_SA}" \
  --role="roles/artifactregistry.writer" \
  --project="$PROJECT_ID" \
  --quiet >/dev/null

retry gcloud storage buckets add-iam-policy-binding "gs://${BUILD_BUCKET}" \
  --member="serviceAccount:${BUILD_SA}" \
  --role="roles/storage.objectViewer" \
  --project="$PROJECT_ID" \
  --quiet >/dev/null

# Only project-level binding; removed explicitly by gcp-teardown.sh.
retry gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:${BUILD_SA}" \
  --role="roles/logging.logWriter" \
  --condition=None \
  --quiet >/dev/null

echo "7/7 Creating Secret Manager shells & per-secret IAM (Sync SA only)..."
for source in "${SOURCES[@]}"; do
  secret_name="simplefin-${source}-credentials"

  if ! gcloud secrets describe "$secret_name" --project="$PROJECT_ID" --quiet >/dev/null 2>&1; then
    gcloud secrets create "$secret_name" \
      --replication-policy=user-managed \
      --locations="$REGION" \
      --project="$PROJECT_ID" \
      --quiet
  fi

  retry gcloud secrets add-iam-policy-binding "$secret_name" \
    --member="serviceAccount:${SYNC_SA}" \
    --role="roles/secretmanager.secretAccessor" \
    --project="$PROJECT_ID" \
    --quiet >/dev/null
done

echo ""
echo "Bootstrap complete. Next steps (use the same ENABLED_SOURCES for every script):"
echo "  1. Populate secrets: ./scripts/set-secrets.sh $PROJECT_ID all"
echo "  2. Deploy services:  ./scripts/deploy.sh $PROJECT_ID"
