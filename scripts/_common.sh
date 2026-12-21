# Shared helpers sourced by gcp-bootstrap.sh, deploy.sh, gcp-teardown.sh, set-secrets.sh,
# and headed-sync.sh.

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# Prefers .venv, then python3; both must be 3.12+ (stock macOS /usr/bin/python3 is 3.9).
find_python() {
  local candidate py
  for candidate in "${REPO_ROOT}/.venv/bin/python" python3; do
    py="$(command -v "$candidate" 2>/dev/null)" || continue
    if "$py" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; then
      printf '%s\n' "$py"
      return 0
    fi
  done
  echo "Error: Python 3.12+ is required (create .venv as described in README)." >&2
  exit 1
}

known_sources_csv() {
  local py
  py="$(find_python)" || return 1
  PYTHONPATH="${REPO_ROOT}/src" "$py" -m simplefin_bridge.cli list-sources
}

# Retries a command to ride out IAM eventual consistency (e.g. just-created service accounts).
retry() {
  local attempt=1 max_attempts=6
  until "$@"; do
    if (( attempt >= max_attempts )); then
      return 1
    fi
    echo "  Attempt ${attempt}/${max_attempts} failed; retrying in 10s..." >&2
    attempt=$((attempt + 1))
    sleep 10
  done
}

# Sets SOURCES (array) and ENABLED_SOURCES_NORM (comma list) from a comma-separated list.
# Defaults to all registered sources when the input is empty.
parse_enabled_sources() {
  local raw="${1:-}" source known_csv
  known_csv="$(known_sources_csv)"
  if [[ -z "$raw" ]]; then
    raw="$known_csv"
  fi
  ENABLED_SOURCES_NORM="${raw//[[:space:]]/}"
  IFS=',' read -r -a SOURCES <<< "$ENABLED_SOURCES_NORM"
  if [[ ${#SOURCES[@]} -eq 0 ]]; then
    echo "Error: ENABLED_SOURCES must contain at least one source ID." >&2
    exit 1
  fi
  for source in "${SOURCES[@]}"; do
    if [[ ! "$source" =~ ^[a-z0-9][a-z0-9_-]*$ ]]; then
      echo "Error: invalid source ID '$source' in ENABLED_SOURCES." >&2
      exit 1
    fi
    if [[ ",${known_csv}," != *",${source},"* ]]; then
      echo "Error: unknown source '$source' in ENABLED_SOURCES (known: ${known_csv})." >&2
      exit 1
    fi
  done
}
