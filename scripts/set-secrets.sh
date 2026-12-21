#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_common.sh
source "${SCRIPT_DIR}/_common.sh"

if [[ $# -ne 2 ]]; then
  echo "Usage: $0 <GCP_PROJECT_ID> <source|all>" >&2
  echo "Optional env: ENABLED_SOURCES=<csv> (used when target is 'all')" >&2
  exit 1
fi

PROJECT_ID="$1"
TARGET="$2"
PYTHON="${REPO_ROOT}/.venv/bin/python"

command -v gcloud >/dev/null 2>&1 || { echo "gcloud CLI is required." >&2; exit 1; }
[[ -x "$PYTHON" ]] || { echo "Missing $PYTHON; create the venv first (see README)." >&2; exit 1; }

if [[ "$TARGET" == "all" ]]; then
  parse_enabled_sources "${ENABLED_SOURCES:-}"
else
  parse_enabled_sources "$TARGET"
fi

for source in "${SOURCES[@]}"; do
  # Provider modules prompt on stderr and print validated JSON on stdout; holding it in a
  # variable ensures validation failures abort before upload and secrets never hit argv/disk.
  payload="$(PYTHONPATH="${REPO_ROOT}/src" "$PYTHON" -m simplefin_bridge.cli prompt-secret --source "$source")"
  secret_name="simplefin-${source}-credentials"

  printf '%s' "$payload" | gcloud secrets versions add "$secret_name" \
    --data-file=- \
    --project="$PROJECT_ID" \
    --quiet

  unset payload
  echo "Added new version to ${secret_name}."
done
