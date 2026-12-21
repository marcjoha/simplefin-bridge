#!/usr/bin/env bash
# Run one live sync in a visible Chromium window on your laptop to verify a browser-based source.
# User-run only: agents must never run this (see AGENTS.md). Makes one real upstream login
# and writes no GCS state (uses a throwaway local state dir).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_common.sh
source "${SCRIPT_DIR}/_common.sh"

if [[ $# -ne 2 ]]; then
  echo "Usage: $0 <GCP_PROJECT_ID> <SOURCE_ID>" >&2
  exit 1
fi

PROJECT_ID="$1"
SOURCE_ID="$2"
PYTHON="${REPO_ROOT}/.venv/bin/python"

[[ -x "$PYTHON" ]] || { echo "Missing $PYTHON; create the venv first (see README)." >&2; exit 1; }

parse_enabled_sources "$SOURCE_ID"
if [[ ${#SOURCES[@]} -ne 1 ]]; then
  echo "Error: specify a single source ID." >&2
  exit 1
fi
SOURCE_ID="${SOURCES[0]}"

if ! PYTHONPATH="${REPO_ROOT}/src" "$PYTHON" -c \
  'import sys; from simplefin_bridge.sources.registry import SOURCE_SPECS; sys.exit(0 if SOURCE_SPECS[sys.argv[1]].supports_headed else 1)' \
  "$SOURCE_ID"; then
  echo "Error: source '${SOURCE_ID}' does not support headed mode." >&2
  exit 1
fi

if ! "$PYTHON" -c "import playwright" >/dev/null 2>&1; then
  echo "Playwright is not installed in .venv. Install it with:" >&2
  echo "  .venv/bin/pip install -r requirements-sync.txt && .venv/bin/playwright install chromium" >&2
  exit 1
fi

WORK_DIR="$(mktemp -d)"  # created with mode 0700
trap 'rm -rf "$WORK_DIR"' EXIT

mkdir -p "${WORK_DIR}/${SOURCE_ID}"
gcloud secrets versions access latest \
  --secret="simplefin-${SOURCE_ID}-credentials" \
  --project="$PROJECT_ID" \
  --quiet > "${WORK_DIR}/${SOURCE_ID}/credentials.json"

cd "$REPO_ROOT"
PYTHONPATH=src \
  SOURCE_MODE=live \
  ENABLED_SOURCES="$SOURCE_ID" \
  STATE_BACKEND=local \
  LOCAL_STATE_DIR="${WORK_DIR}/state" \
  SECRETS_DIR="${WORK_DIR}" \
  HEADED=1 \
  "$PYTHON" -m simplefin_bridge.cli sync --source="$SOURCE_ID"

echo "Note: if this source uses TOTP 2FA, wait at least 30s before running another sync so the code rotates."
