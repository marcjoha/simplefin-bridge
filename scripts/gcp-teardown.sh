#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_common.sh
source "${SCRIPT_DIR}/_common.sh"

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <GCP_PROJECT_ID>" >&2
  echo "Optional env: REGION=europe-north2 SCHEDULER_REGION=europe-west1 ENABLED_SOURCES=<csv> GCS_BUCKET=<bucket> BUILD_BUCKET=<bucket> AR_REPO=simplefin-bridge" >&2
  exit 1
fi

PROJECT_ID="$1"
REGION="${REGION:-europe-north2}"
SCHEDULER_REGION="${SCHEDULER_REGION:-europe-west1}"
ENABLED_SOURCES="${ENABLED_SOURCES:-}"
GCS_BUCKET="${GCS_BUCKET:-${PROJECT_ID}-simplefin-bridge-state}"
BUILD_BUCKET="${BUILD_BUCKET:-${PROJECT_ID}-simplefin-bridge-build}"
AR_REPO="${AR_REPO:-simplefin-bridge}"

API_SERVICE="simplefin-bridge-api"
SYNC_JOB="simplefin-bridge-sync"
SCHEDULER_JOB="simplefin-bridge-sync-schedule"

API_SA="simplefin-api-sa@${PROJECT_ID}.iam.gserviceaccount.com"
SYNC_SA="simplefin-sync-sa@${PROJECT_ID}.iam.gserviceaccount.com"
SCHEDULER_SA="simplefin-scheduler-sa@${PROJECT_ID}.iam.gserviceaccount.com"
BUILD_SA="simplefin-build-sa@${PROJECT_ID}.iam.gserviceaccount.com"

parse_enabled_sources "$ENABLED_SOURCES"

echo "This will PERMANENTLY delete the following simplefin-bridge resources in project '${PROJECT_ID}' (${REGION}):"
echo "  - Cloud Scheduler job:  ${SCHEDULER_JOB} (${SCHEDULER_REGION})"
echo "  - Cloud Run service:    ${API_SERVICE}"
echo "  - Cloud Run job:        ${SYNC_JOB}"
echo "  - Artifact Registry:    ${AR_REPO}"
echo "  - GCS bucket & state:   gs://${GCS_BUCKET}"
echo "  - GCS build staging:    gs://${BUILD_BUCKET}"
for source in "${SOURCES[@]}"; do
  echo "  - Secret Manager:       simplefin-${source}-credentials"
done
echo "  - Project IAM binding:  roles/logging.logWriter for ${BUILD_SA}"
echo "  - Service accounts:     ${API_SA}, ${SYNC_SA}, ${SCHEDULER_SA}, ${BUILD_SA}"
echo ""
echo "Not touched (shared-project safe): enabled GCP APIs and Cloud Build history/logs."
echo ""
read -r -p "Type the project ID '${PROJECT_ID}' to confirm teardown: " confirm
if [[ "$confirm" != "$PROJECT_ID" ]]; then
  echo "Aborted." >&2
  exit 1
fi

echo ""
echo "1/8 Deleting Cloud Scheduler job '${SCHEDULER_JOB}' (${SCHEDULER_REGION})..."
if gcloud scheduler jobs describe "$SCHEDULER_JOB" --location="$SCHEDULER_REGION" --project="$PROJECT_ID" --quiet >/dev/null 2>&1; then
  gcloud scheduler jobs delete "$SCHEDULER_JOB" \
    --location="$SCHEDULER_REGION" \
    --project="$PROJECT_ID" \
    --quiet
else
  echo "  Not found, skipping."
fi

echo "2/8 Deleting Cloud Run service '${API_SERVICE}'..."
if gcloud run services describe "$API_SERVICE" --region="$REGION" --project="$PROJECT_ID" --quiet >/dev/null 2>&1; then
  gcloud run services delete "$API_SERVICE" \
    --region="$REGION" \
    --project="$PROJECT_ID" \
    --quiet
else
  echo "  Not found, skipping."
fi

echo "3/8 Deleting Cloud Run job '${SYNC_JOB}'..."
if gcloud run jobs describe "$SYNC_JOB" --region="$REGION" --project="$PROJECT_ID" --quiet >/dev/null 2>&1; then
  gcloud run jobs delete "$SYNC_JOB" \
    --region="$REGION" \
    --project="$PROJECT_ID" \
    --quiet
else
  echo "  Not found, skipping."
fi

echo "4/8 Deleting Artifact Registry repository '${AR_REPO}'..."
if gcloud artifacts repositories describe "$AR_REPO" --location="$REGION" --project="$PROJECT_ID" --quiet >/dev/null 2>&1; then
  gcloud artifacts repositories delete "$AR_REPO" \
    --location="$REGION" \
    --project="$PROJECT_ID" \
    --quiet
else
  echo "  Not found, skipping."
fi

echo "5/8 Deleting private GCS buckets..."
for bucket in "$GCS_BUCKET" "$BUILD_BUCKET"; do
  if gcloud storage buckets describe "gs://${bucket}" --project="$PROJECT_ID" --quiet >/dev/null 2>&1; then
    gcloud storage rm --recursive "gs://${bucket}" \
      --project="$PROJECT_ID" \
      --quiet
  else
    echo "  gs://${bucket} not found, skipping."
  fi
done

echo "6/8 Deleting Secret Manager secrets..."
for source in "${SOURCES[@]}"; do
  secret_name="simplefin-${source}-credentials"
  if gcloud secrets describe "$secret_name" --project="$PROJECT_ID" --quiet >/dev/null 2>&1; then
    gcloud secrets delete "$secret_name" \
      --project="$PROJECT_ID" \
      --quiet
  else
    echo "  ${secret_name} not found, skipping."
  fi
done

# Remove before deleting the SA so no orphaned 'deleted:serviceAccount:' member lingers.
echo "7/8 Removing project-level IAM binding for the Cloud Build SA..."
existing_binding="$(gcloud projects get-iam-policy "$PROJECT_ID" \
  --flatten="bindings[].members" \
  --filter="bindings.role=roles/logging.logWriter AND bindings.members=serviceAccount:${BUILD_SA}" \
  --format="value(bindings.role)" \
  --quiet)"
if [[ -n "$existing_binding" ]]; then
  gcloud projects remove-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:${BUILD_SA}" \
    --role="roles/logging.logWriter" \
    --condition=None \
    --quiet >/dev/null
else
  echo "  Not found, skipping."
fi

echo "8/8 Deleting dedicated service accounts..."
for sa_email in "$API_SA" "$SYNC_SA" "$SCHEDULER_SA" "$BUILD_SA"; do
  if gcloud iam service-accounts describe "$sa_email" --project="$PROJECT_ID" --quiet >/dev/null 2>&1; then
    gcloud iam service-accounts delete "$sa_email" \
      --project="$PROJECT_ID" \
      --quiet
  else
    echo "  ${sa_email} not found, skipping."
  fi
done

echo ""
echo "Teardown complete for project '${PROJECT_ID}'."
