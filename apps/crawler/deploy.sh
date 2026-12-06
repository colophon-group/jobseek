#!/usr/bin/env bash
# Deploy crawler containers on Hetzner (worker machine).
# Postgres runs on a separate dedicated machine.
# Called by CI with env vars set from GitHub secrets.
set -euo pipefail

# Arm private-key transport cleanup before locks, environment preflight, or
# rollback setup. The workflow gives every attempt an exact remote identity so
# concurrent or retried deploys never share a sensitive staging path.
INCOMING_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLAIMANT_CREDENTIAL_ARCHIVE=""
if [[ "${JOBSEEK_DEPLOY_REVISION:-}" =~ ^[0-9a-f]{40}$ &&
  "${JOBSEEK_CLAIMANT_CREDENTIAL_RUN_ID:-}" =~ ^[1-9][0-9]*-[1-9][0-9]*$
]]; then
  CLAIMANT_CREDENTIAL_ARCHIVE="${INCOMING_DIR}/lightpanda-claimant-credentials-${JOBSEEK_DEPLOY_REVISION}-${JOBSEEK_CLAIMANT_CREDENTIAL_RUN_ID}.tar"
fi

cleanup_claimant_credential_archive() {
  local expected=""

  if [[ -z "$CLAIMANT_CREDENTIAL_ARCHIVE" ]]; then
    return 0
  fi
  expected="${INCOMING_DIR}/lightpanda-claimant-credentials-${JOBSEEK_DEPLOY_REVISION}-${JOBSEEK_CLAIMANT_CREDENTIAL_RUN_ID}.tar"
  if [[ "$CLAIMANT_CREDENTIAL_ARCHIVE" != "$expected" ]]; then
    echo "ERROR: refusing to remove an unsafe claimant credential archive path" >&2
    return 1
  fi
  rm -f -- "$CLAIMANT_CREDENTIAL_ARCHIVE"
  [[ ! -e "$CLAIMANT_CREDENTIAL_ARCHIVE" && ! -L "$CLAIMANT_CREDENTIAL_ARCHIVE" ]]
}

cleanup_claimant_credential_archive_on_exit() {
  local exit_code="${1:-1}"
  local cleanup_status=0

  trap - ERR EXIT HUP INT TERM
  if declare -F cleanup_claimant_credential_archive >/dev/null; then
    cleanup_claimant_credential_archive || cleanup_status=$?
  fi
  if ((exit_code == 0 && cleanup_status != 0)); then
    exit_code=$cleanup_status
  fi
  exit "$exit_code"
}

trap 'cleanup_claimant_credential_archive_on_exit $?' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# Serialize deploys with host-scheduled data maintenance. The database-level
# reconciler lock prevents duplicate jobs, while this host lock also closes
# the race where a new timer starts after deploy preflight but before the old
# writer containers are quiesced.
exec 9>/run/lock/jobseek-crawler-mutation.lock
flock -w 7200 9 || {
  echo "ERROR: timed out waiting for the crawler mutation lock" >&2
  exit 1
}

# ── Validate required env vars ─────────────────────────────────────────
required_vars=(
  OWNER
  GHCR_PULL_USERNAME
  GHCR_PULL_TOKEN
  CRAWLER_IMAGE_TAG
  CRAWLER_IMAGE_REF
  BROWSER_IMAGE_REF
  JOBSEEK_DEPLOY_REVISION
  JOBSEEK_CLAIMANT_CREDENTIAL_RUN_ID
  JOBSEEK_CLAIMANT_CREDENTIAL_ARCHIVE_SHA256
  JOBSEEK_RUNTIME_CONTRACT_SHA256
  JOBSEEK_DATA_CONTRACT_SHA256
  JOBSEEK_PREVIOUS_DATA_REVISION
  JOBSEEK_PREVIOUS_RUNTIME_CONTRACT_SHA256
  JOBSEEK_PREVIOUS_DATA_CONTRACT_SHA256
  JOBSEEK_PREVIOUS_DATA_CANDIDATE_ID
  JOBSEEK_PREVIOUS_DATA_ARCHIVE_SHA256
  JOBSEEK_RECONCILIATION_WRAPPER_SHA256
  LOCAL_DATABASE_URL
  R2_ACCESS_KEY_ID
  R2_SECRET_ACCESS_KEY
  R2_ENDPOINT_URL
  R2_DOMAIN_URL
  R2_BUCKET
  GRAFANA_PROM_URL
  GRAFANA_PROM_USERNAME
  GRAFANA_PROM_PASSWORD
  GRAFANA_LOKI_URL
  GRAFANA_LOKI_USERNAME
  GRAFANA_LOKI_PASSWORD
  TYPESENSE_HOST
  TYPESENSE_PORT
  TYPESENSE_PROTOCOL
  TYPESENSE_OPERATIONS_KEY
)

missing=()
for var in "${required_vars[@]}"; do
  if [[ -z "${!var:-}" ]]; then
    missing+=("$var")
  fi
done

if [[ ${#missing[@]} -gt 0 ]]; then
  echo "ERROR: Missing required env vars: ${missing[*]}" >&2
  exit 1
fi

DEPLOY_DIR="/home/deploy"
ORDINARY_GO_RECEIPT="$DEPLOY_DIR/.ordinary-go-owner-v1"
if [[ -e "$ORDINARY_GO_RECEIPT" || -L "$ORDINARY_GO_RECEIPT" ]]; then
  echo "ERROR: native ordinary ownership is active or pending; use its supported cold retirement before deploy" >&2
  exit 1
fi
if [[ "${JOBSEEK_CRAWLER_RUNTIME_BACKEND:-legacy}" == go &&
      ( -e "$DEPLOY_DIR/.lightpanda-b0-active-v1" || -L "$DEPLOY_DIR/.lightpanda-b0-active-v1" ) ]]; then
  echo "ERROR: retire B0 ownership through its supported cold rollback before selecting the default Go runtime" >&2
  exit 1
fi
LIGHTPANDA_B0_ACTIVE_RECEIPT="$DEPLOY_DIR/.lightpanda-b0-active-v1"
if [[ -e "$LIGHTPANDA_B0_ACTIVE_RECEIPT" || -L "$LIGHTPANDA_B0_ACTIVE_RECEIPT" ]]; then
  echo "ERROR: Go Lightpanda B0 is active; ordinary crawler deploy is held until the explicit cold rollback removes ${LIGHTPANDA_B0_ACTIVE_RECEIPT}" >&2
  exit 1
fi
STAGED_BRIDGE_VERIFIER="$INCOMING_DIR/scripts/verify-crawler-release-bridge.py"
ACTIVE_BRIDGE_VERIFIER="$DEPLOY_DIR/scripts/verify-crawler-release-bridge.py"
BRIDGE_VERIFIER="$STAGED_BRIDGE_VERIFIER"
ENV_FILE="$DEPLOY_DIR/.env"
ROLLBACK_ENV_FILE="$DEPLOY_DIR/.env.rollback"
ROLLBACK_SPEC_ARCHIVE="$DEPLOY_DIR/.deploy-spec.rollback.tar"
ROLLBACK_POOL_OVERRIDE="$DEPLOY_DIR/.crawler-rollback-pool-budget.override.yml"
ROLLBACK_POOL_OVERRIDE_SOURCE="$INCOMING_DIR/rollback-pool-budget.override.yml"
CLAIMANT_CREDENTIAL_ROOT="$DEPLOY_DIR/.local/share/jobseek-lightpanda-claimant/credentials"
ACTIVE_RELEASE_ROOT="$DEPLOY_DIR/.crawler-release-generations"
ACTIVE_RELEASE_POINTER="$DEPLOY_DIR/.crawler-active-release"
GUARDED_PUBLICATION_LEDGER="$DEPLOY_DIR/.crawler-guarded-publications"
LEGACY_DEPLOY_SUCCESS_FILE="$DEPLOY_DIR/.crawler-deploy-success.env"
ACTIVE_RELEASE_DIR=""
ACTIVE_COMPOSE_SNAPSHOT=""
ACTIVE_COMPOSE_SNAPSHOT_SHA256=""
ACTIVE_ENV_SNAPSHOT=""
ACTIVE_ENV_SNAPSHOT_SHA256=""
DEPLOY_SUCCESS_FILE=""
ACTIVE_RELEASE_MANIFEST=""
ACTIVE_RELEASE_FORMAT=""
ACTIVE_IMAGE_OVERRIDE=""
ACTIVE_DATA_SNAPSHOT=""
ACTIVE_DATA_FILES_MANIFEST=""
ROLLBACK_ACTIVE_RELEASE_TARGET=""
ROLLBACK_ACTIVE_IMAGE_OVERRIDE=""
ROLLBACK_SYNC_WEB_DATABASE_URL=""
LIGHTPANDA_B0_CREDENTIAL_DIR=""
MIGRATION_CUTOVER_REACHED=0
FORWARD_SYNC_STARTED=0
FORWARD_DATA_STAGING_ROOT=""
FORWARD_DATA_SNAPSHOT=""
FORWARD_DATA_FILES_MANIFEST=""
GHCR_DOCKER_CONFIG=""
ENV_FILE_WAS_PRESENT=0
ROLLBACK_ARMED=0
ROLLBACK_RUNNING=0
ROLLBACK_SPEC_PRESENCE_NAME=.jobseek-deploy-spec-presence-v1
DEPLOY_SPEC_FILES=(
  deploy.sh
  deploy_helpers.sh
  docker-compose.yml
  lightpanda-b0-enabled.override.yml
  alloy.river
  scripts/native-deploy-tools.sh
  scripts/crawler-deploy-tools-amd64
  scripts/crawler-deploy-tools-arm64
  scripts/crawler-deploy-tools.source
  scripts/crawler-deploy-tools.sha256
  scripts/lightpanda-claimant-credentials.py
  scripts/lightpanda-b0-cutover.sh
  scripts/ordinary-go-cutover.sh
  scripts/verify-crawler-release-bridge.py
)
if [[ "$INCOMING_DIR" == "$DEPLOY_DIR" ]]; then
  echo "ERROR: deploy artifacts must be staged outside the active deploy directory" >&2
  exit 1
fi
for spec in "${DEPLOY_SPEC_FILES[@]}"; do
  [[ -f "$INCOMING_DIR/$spec" && ! -L "$INCOMING_DIR/$spec" ]] || {
    echo "ERROR: staged deploy artifact is unavailable or unsafe: ${spec}" >&2
    exit 1
  }
done
[[ -f "$INCOMING_DIR/scripts/crawler-csv-sync-host.sh" && \
  ! -L "$INCOMING_DIR/scripts/crawler-csv-sync-host.sh" ]] || {
  echo "ERROR: staged CSV publication helper is unavailable or unsafe" >&2
  exit 1
}
[[ -f "$ROLLBACK_POOL_OVERRIDE_SOURCE" && ! -L "$ROLLBACK_POOL_OVERRIDE_SOURCE" ]] || {
  echo "ERROR: staged rollback pool-budget override is unavailable or unsafe" >&2
  exit 1
}
[[ -f "$CLAIMANT_CREDENTIAL_ARCHIVE" && ! -L "$CLAIMANT_CREDENTIAL_ARCHIVE" ]] || {
  echo "ERROR: staged Lightpanda claimant credential bundle is unavailable or unsafe" >&2
  exit 1
}
# Staged path is intentionally dynamic; the workflow verifies and supplies it.
# shellcheck disable=SC1091
source "$INCOMING_DIR/deploy_helpers.sh"
IMAGE_TAG="$CRAWLER_IMAGE_TAG"
REDIS_IMAGE="redis:8-alpine@sha256:978f0e01593e65eed801f2402944efcd936d43b5027e4908a7897baf88ed6241"
DEPLOY_MIN_FREE_KB="${DEPLOY_MIN_FREE_KB:-5242880}" # 5 GiB hard floor.
DEPLOY_PRUNE_FREE_KB="${DEPLOY_PRUNE_FREE_KB:-10485760}" # Prune cache below 10 GiB.
COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-$(basename "$DEPLOY_DIR")}"
export COMPOSE_PROJECT_NAME
# New releases are native-only. Older authenticated generations retain their
# archived topology and remain available to the rollback path below.
CRAWLER_RUNTIME_BACKEND="${JOBSEEK_CRAWLER_RUNTIME_BACKEND:-go}"
[[ "$CRAWLER_RUNTIME_BACKEND" == go ]] || {
  echo "ERROR: incoming crawler runtime must use the native Go topology" >&2
  exit 1
}
CRAWLER_STACK_SERVICES=(redis ordinary-go lease-reaper exporter drain alloy)
ORDINARY_GO_WORKER_MODE=default
ORDINARY_GO_RENDERED_DETAILS=enabled
ORDINARY_GO_RESTART_POLICY=unless-stopped
CRAWLER_COMPOSE_PROFILES=ordinary-go
EXERCISE_COLD_ROLLBACK="${JOBSEEK_EXERCISE_COLD_ROLLBACK:-false}"
case "$EXERCISE_COLD_ROLLBACK" in
  false|true) ;;
  *) echo "ERROR: cold rollback exercise selection is invalid" >&2; exit 1 ;;
esac
# Operator ceiling for board disables in this deploy's forward registry sync.
ALLOW_BOARD_DISABLES="${JOBSEEK_ALLOW_BOARD_DISABLES:-}"
[[ -z "$ALLOW_BOARD_DISABLES" || "$ALLOW_BOARD_DISABLES" =~ ^[1-9][0-9]{0,5}$ ]] || {
  echo "ERROR: JOBSEEK_ALLOW_BOARD_DISABLES must be a positive whole number" >&2
  exit 1
}
MAINTENANCE_OPERATION=crawler-deploy
MAINTENANCE_ISSUE=3409
MAINTENANCE_BUDGET_SECONDS=1800
MAINTENANCE_MARKER_NAME=""
if [[ ! "$JOBSEEK_DEPLOY_REVISION" =~ ^[0-9a-f]{40}$ ]]; then
  echo "ERROR: JOBSEEK_DEPLOY_REVISION must be a full lowercase Git commit SHA" >&2
  exit 1
fi
if [[ ! "$JOBSEEK_CLAIMANT_CREDENTIAL_RUN_ID" =~ ^[1-9][0-9]*-[1-9][0-9]*$ ]]; then
  echo "ERROR: JOBSEEK_CLAIMANT_CREDENTIAL_RUN_ID must be a canonical run-attempt pair" >&2
  exit 1
fi
if [[ ! "$JOBSEEK_CLAIMANT_CREDENTIAL_ARCHIVE_SHA256" =~ ^[0-9a-f]{64}$ ]]; then
  echo "ERROR: JOBSEEK_CLAIMANT_CREDENTIAL_ARCHIVE_SHA256 must be a lowercase SHA-256" >&2
  exit 1
fi
if [[ ! "$JOBSEEK_RUNTIME_CONTRACT_SHA256" =~ ^[0-9a-f]{64}$ ]]; then
  echo "ERROR: JOBSEEK_RUNTIME_CONTRACT_SHA256 must be a lowercase SHA-256" >&2
  exit 1
fi
if [[ ! "$JOBSEEK_DATA_CONTRACT_SHA256" =~ ^[0-9a-f]{64}$ ||
  ! "$JOBSEEK_PREVIOUS_RUNTIME_CONTRACT_SHA256" =~ ^[0-9a-f]{64}$ ||
  ! "$JOBSEEK_PREVIOUS_DATA_CONTRACT_SHA256" =~ ^[0-9a-f]{64}$ ||
  ! "$JOBSEEK_PREVIOUS_DATA_ARCHIVE_SHA256" =~ ^[0-9a-f]{64}$ ||
  ! "$JOBSEEK_PREVIOUS_DATA_REVISION" =~ ^[0-9a-f]{40}$ ||
  ! "$JOBSEEK_PREVIOUS_DATA_CANDIDATE_ID" =~ ^${JOBSEEK_PREVIOUS_DATA_REVISION}-[1-9][0-9]*-[1-9][0-9]*$
]]; then
  echo "ERROR: crawler data publication identity is invalid" >&2
  exit 1
fi
if [[ ! "$OWNER" =~ ^[a-z0-9]+(-[a-z0-9]+)*$ ]]; then
  echo "ERROR: OWNER must be a lowercase GitHub owner" >&2
  exit 1
fi
if [[ ! "$IMAGE_TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+(-build\.[1-9][0-9]*\.g[0-9a-f]{7,12})?$ ]]; then
  echo "ERROR: CRAWLER_IMAGE_TAG must be a versioned release/build tag" >&2
  exit 1
fi
if [[ ! "$CRAWLER_IMAGE_REF" =~ ^ghcr\.io/${OWNER}/jobseek-crawler@sha256:[0-9a-f]{64}$ ]]; then
  echo "ERROR: CRAWLER_IMAGE_REF must be an immutable crawler digest" >&2
  exit 1
fi
if [[ ! "$BROWSER_IMAGE_REF" =~ ^ghcr\.io/${OWNER}/jobseek-crawler-browser@sha256:[0-9a-f]{64}$ ]]; then
  echo "ERROR: BROWSER_IMAGE_REF must be an immutable crawler-browser digest" >&2
  exit 1
fi
if [[ ! "$JOBSEEK_RECONCILIATION_WRAPPER_SHA256" =~ ^[0-9a-f]{64}$ ]]; then
  echo "ERROR: JOBSEEK_RECONCILIATION_WRAPPER_SHA256 must be a lowercase SHA-256" >&2
  exit 1
fi
MAINTENANCE_PROVENANCE_LABELS=(
  --label "com.docker.compose.project=${COMPOSE_PROJECT_NAME}"
  --label com.docker.compose.container-number=1
  --label com.docker.compose.oneoff=True
  --label "jobseek.maintenance.operation=${MAINTENANCE_OPERATION}"
  --label "jobseek.maintenance.issue=${MAINTENANCE_ISSUE}"
  --label "jobseek.maintenance.revision=${JOBSEEK_DEPLOY_REVISION}"
  --label "jobseek.maintenance.budget-seconds=${MAINTENANCE_BUDGET_SECONDS}"
)
ALLOY_IMAGE="grafana/alloy:v1.19.2@sha256:b8ec653c44235fbe910879145dac3597d66b0aaecf60bcbbe82580767771a839"
ALLOY_STATE_ACTIVATION_REQUIRED=0

cleanup_ghcr_docker_config() {
  local config_dir="${GHCR_DOCKER_CONFIG:-}"

  if [[ -z "$config_dir" ]]; then
    unset DOCKER_CONFIG
    return 0
  fi
  if [[ "$config_dir" != "$DEPLOY_DIR"/.ghcr-docker-config.* ||
    ! -d "$config_dir" || -L "$config_dir" ]]
  then
    echo "ERROR: refusing to remove an unsafe GHCR Docker config path" >&2
    return 1
  fi
  rm -rf -- "$config_dir"
  GHCR_DOCKER_CONFIG=""
  unset DOCKER_CONFIG
}

cleanup_ghcr_docker_config_on_exit() {
  local exit_code="${1:-1}"
  local cleanup_status=0

  trap - ERR EXIT HUP INT TERM
  if declare -F cleanup_claimant_credential_archive >/dev/null; then
    cleanup_claimant_credential_archive || cleanup_status=$?
  fi
  cleanup_ghcr_docker_config || cleanup_status=$?
  if ((exit_code == 0 && cleanup_status != 0)); then
    exit_code=$cleanup_status
  fi
  exit "$exit_code"
}

initialize_ghcr_docker_config() {
  GHCR_DOCKER_CONFIG="$(mktemp -d "${DEPLOY_DIR}/.ghcr-docker-config.XXXXXX")"
  chmod 0700 "$GHCR_DOCKER_CONFIG"
  export DOCKER_CONFIG="$GHCR_DOCKER_CONFIG"
  trap 'cleanup_ghcr_docker_config_on_exit $?' EXIT
  trap 'exit 129' HUP
  trap 'exit 130' INT
  trap 'exit 143' TERM

  if ! printf '%s' "$GHCR_PULL_TOKEN" |
    docker login ghcr.io --username "$GHCR_PULL_USERNAME" --password-stdin >/dev/null
  then
    echo "ERROR: failed to authenticate GHCR image pulls" >&2
    return 1
  fi
  unset GHCR_PULL_TOKEN GHCR_PULL_USERNAME
}

stop_maintenance_window() {
  if [[ -z "$MAINTENANCE_MARKER_NAME" ]]; then
    return 0
  fi
  docker stop --time=1 "$MAINTENANCE_MARKER_NAME" >/dev/null 2>&1 || true
  docker rm -f "$MAINTENANCE_MARKER_NAME" >/dev/null 2>&1 || true
  MAINTENANCE_MARKER_NAME=""
}

start_maintenance_window() {
  local marker_image

  MAINTENANCE_MARKER_NAME="jobseek-maintenance-window-crawler-deploy-${JOBSEEK_DEPLOY_REVISION:0:12}"
  marker_image="$(docker inspect --format '{{.Image}}' "${COMPOSE_PROJECT_NAME}-redis-1" 2>/dev/null || true)"
  if [[ ! "$marker_image" =~ ^sha256:[0-9a-f]{64}$ ]]; then
    docker pull "$REDIS_IMAGE" >/dev/null
    marker_image="$(docker image inspect --format '{{.Id}}' "$REDIS_IMAGE")"
  fi
  [[ "$marker_image" =~ ^sha256:[0-9a-f]{64}$ ]] || {
    echo "ERROR: a local Redis image is required for the maintenance marker" >&2
    return 1
  }

  docker run --detach --rm \
    --name "$MAINTENANCE_MARKER_NAME" \
    --network none \
    --read-only \
    --cap-drop ALL \
    --security-opt no-new-privileges \
    --memory 16m \
    --cpus 0.05 \
    --pids-limit 16 \
    "${MAINTENANCE_PROVENANCE_LABELS[@]}" \
    --label com.docker.compose.service=maintenance-window \
    "$marker_image" \
    /bin/sh -c \
    "trap 'exit 0' TERM INT; sleep 28800" >/dev/null
}

verify_active_snapshot_file() {
  local snapshot="$1"
  local digest_file="$2"
  local label="$3"
  local expected actual

  [[ -f "$snapshot" && ! -L "$snapshot" ]] || {
    echo "ERROR: crawler-confirmed active ${label} snapshot is unavailable or unsafe" >&2
    return 1
  }
  [[ -f "$digest_file" && ! -L "$digest_file" ]] || {
    echo "ERROR: crawler-confirmed active ${label} digest is unavailable or unsafe" >&2
    return 1
  }
  expected="$(tr -d '[:space:]' <"$digest_file")"
  [[ "$expected" =~ ^[0-9a-f]{64}$ ]] || {
    echo "ERROR: crawler-confirmed active ${label} digest is invalid" >&2
    return 1
  }
  actual="$(sha256sum "$snapshot" | awk '{print $1}')"
  [[ "$actual" == "$expected" ]] || {
    echo "ERROR: crawler-confirmed active ${label} snapshot failed verification" >&2
    return 1
  }
}

verify_exact_csv_tree() {
  local data_dir="$1" files_manifest="$2"
  [[ -d "$data_dir" && ! -L "$data_dir" && \
    -f "$files_manifest" && ! -L "$files_manifest" ]] || {
    echo "ERROR: crawler active CSV snapshot is unavailable or unsafe" >&2
    return 1
  }
  env -i "$NATIVE_DEPLOY_TOOLS" csv-verify "$data_dir" "$files_manifest"
}

write_exact_csv_manifest() {
  local data_dir="$1" files_manifest="$2"
  env -i "$NATIVE_DEPLOY_TOOLS" csv-manifest "$data_dir" "$files_manifest"
  chmod 0644 "$files_manifest"
}

read_exact_release_value() {
  local file="$1"
  local key="$2"
  local -a values=()

  [[ -f "$file" && ! -L "$file" ]] || return 1
  mapfile -t values < <(sed -n "s/^${key}=//p" "$file")
  (( ${#values[@]} == 1 )) || return 1
  printf '%s\n' "${values[0]}"
}

prepare_claimant_credential_generation() {
  local deploy_uid deploy_gid prepared="" prepared_name="" status=0

  if [[ ! -e "$CLAIMANT_CREDENTIAL_ROOT" && ! -L "$CLAIMANT_CREDENTIAL_ROOT" ]]; then
    install -d -m 0700 "$CLAIMANT_CREDENTIAL_ROOT"
  fi
  [[ -d "$CLAIMANT_CREDENTIAL_ROOT" && ! -L "$CLAIMANT_CREDENTIAL_ROOT" ]] || {
    echo "ERROR: claimant credential root is unsafe" >&2
    return 1
  }
  chmod 0700 "$CLAIMANT_CREDENTIAL_ROOT"
  deploy_uid="$(id -u)"
  deploy_gid="$(id -g)"

  if prepared="$(
    docker run --rm \
      --network none \
      --read-only \
      --cap-drop ALL \
      --security-opt no-new-privileges:true \
      --user "${deploy_uid}:${deploy_gid}" \
      --tmpfs /tmp:rw,noexec,nosuid,nodev,size=1m,mode=1777 \
      --entrypoint /usr/local/bin/go-lightpanda-claimant-credentials \
      --mount "type=bind,source=$CLAIMANT_CREDENTIAL_ARCHIVE,target=/transport/claimant-credentials.tar,readonly" \
      --mount "type=bind,source=$CLAIMANT_CREDENTIAL_ROOT,target=/credentials" \
      "$CRAWLER_IMAGE_REF" \
      prepare \
      --archive /transport/claimant-credentials.tar \
      --archive-sha256 "$JOBSEEK_CLAIMANT_CREDENTIAL_ARCHIVE_SHA256" \
      --revision "$JOBSEEK_DEPLOY_REVISION" \
      --root /credentials \
      --service-host 10.0.0.5
  )"; then
    :
  else
    status=$?
  fi
  # The transport archive contains the claimant private key. Remove the exact
  # staged file on both success and validation failure; installed generations
  # are the only durable source.
  rm -f -- "$CLAIMANT_CREDENTIAL_ARCHIVE" || status=$?
  (( status == 0 )) || return "$status"
  [[ "$prepared" =~ ^/credentials/sha-${JOBSEEK_DEPLOY_REVISION}-[0-9a-f]{64}$ ]] || {
    echo "ERROR: claimant credential installer returned an unsafe generation" >&2
    return 1
  }
  prepared_name="${prepared#/credentials/}"
  prepared="$CLAIMANT_CREDENTIAL_ROOT/$prepared_name"
  [[ "$prepared" == "$LIGHTPANDA_B0_CREDENTIAL_DIR" && -d "$prepared" && ! -L "$prepared" ]] || {
    echo "ERROR: claimant credential installer published an unexpected generation" >&2
    return 1
  }
}

select_claimant_credential_generation() {
  LIGHTPANDA_B0_CREDENTIAL_DIR="${CLAIMANT_CREDENTIAL_ROOT}/sha-${JOBSEEK_DEPLOY_REVISION}-${JOBSEEK_CLAIMANT_CREDENTIAL_ARCHIVE_SHA256}"
}

finalize_claimant_credential_generation() {
  [[ "$LIGHTPANDA_B0_CREDENTIAL_DIR" =~ ^${CLAIMANT_CREDENTIAL_ROOT}/sha-${JOBSEEK_DEPLOY_REVISION}-[0-9a-f]{64}$ && \
    -d "$LIGHTPANDA_B0_CREDENTIAL_DIR" && ! -L "$LIGHTPANDA_B0_CREDENTIAL_DIR" ]] || {
    echo "ERROR: candidate claimant credential generation is unavailable" >&2
    return 1
  }

  # The deploy user cannot assign the numeric claimant identity. Use the
  # already-pulled, networkless slim image for this one exact inode only.
  docker run --rm \
    --network none \
    --read-only \
    --cap-drop ALL \
    --cap-add CHOWN \
    --security-opt no-new-privileges:true \
    --user 0:0 \
    --entrypoint /bin/sh \
    --mount "type=bind,source=$LIGHTPANDA_B0_CREDENTIAL_DIR/client-key.pem,target=/client-key.pem" \
    "$CRAWLER_IMAGE_REF" \
    -ceu 'chown 10001:10001 /client-key.pem'
  [[ "$(stat -c '%u:%g:%a' "$LIGHTPANDA_B0_CREDENTIAL_DIR/client-key.pem")" == \
    10001:10001:400 ]] || {
    echo "ERROR: claimant private-key ownership is unsafe" >&2
    return 1
  }
  for public_file in ca.pem client.pem ca.sha256 server-leaf.sha256 server-spki.sha256; do
    [[ "$(stat -c '%a' "$LIGHTPANDA_B0_CREDENTIAL_DIR/$public_file")" == 444 ]] || {
      echo "ERROR: claimant public credential mode is unsafe" >&2
      return 1
    }
  done

  # Exercise the real installed executable, real mounts, numeric user, and
  # network-none service before the long-running process is allowed to start.
  docker compose run --rm --no-deps lightpanda-claimant \
    /usr/local/bin/lightpanda-b0-supervisor --validate-dark
}

verify_runtime_contract_pair() {
  local environment_file="$1"
  local success_file="$2"
  local required="${3:-0}"
  local -a environment_values=() success_values=()

  mapfile -t environment_values < <(
    sed -n 's/^JOBSEEK_RUNTIME_CONTRACT_SHA256=//p' "$environment_file"
  )
  mapfile -t success_values < <(
    sed -n 's/^JOBSEEK_RUNTIME_CONTRACT_SHA256=//p' "$success_file"
  )
  if (( ${#environment_values[@]} == 0 && ${#success_values[@]} == 0 )); then
    if [[ "$required" == 0 ]]; then
      # Compatibility with pre-v3 release generations committed before issue #7996.
      return 0
    fi
    echo "ERROR: crawler runtime contract is required for v3 release evidence" >&2
    return 1
  fi
  (( ${#environment_values[@]} == 1 && ${#success_values[@]} == 1 )) || {
    echo "ERROR: crawler runtime contract is missing or duplicated" >&2
    return 1
  }
  [[ "${environment_values[0]}" =~ ^[0-9a-f]{64}$ &&
    "${environment_values[0]}" == "${success_values[0]}" ]] || {
    echo "ERROR: crawler runtime contract evidence disagrees" >&2
    return 1
  }
}

load_active_release() {
  local target

  [[ -d "$ACTIVE_RELEASE_ROOT" && ! -L "$ACTIVE_RELEASE_ROOT" ]] || {
    echo "ERROR: crawler active-release generation root is unavailable or unsafe" >&2
    return 1
  }
  [[ -L "$ACTIVE_RELEASE_POINTER" ]] || {
    echo "ERROR: crawler active-release pointer is unavailable or unsafe" >&2
    return 1
  }
  target="$(readlink "$ACTIVE_RELEASE_POINTER")"
  [[ "$target" == "$ACTIVE_RELEASE_ROOT/"* &&
    "${target#"$ACTIVE_RELEASE_ROOT/"}" =~ ^[a-zA-Z0-9._-]+$ ]] || {
    echo "ERROR: crawler active-release pointer escapes its generation root" >&2
    return 1
  }
  [[ -d "$target" && ! -L "$target" ]] || {
    echo "ERROR: crawler active-release generation is unavailable or unsafe" >&2
    return 1
  }

  ACTIVE_RELEASE_DIR="$target"
  ACTIVE_COMPOSE_SNAPSHOT="$target/docker-compose.yml"
  ACTIVE_COMPOSE_SNAPSHOT_SHA256="$target/docker-compose.sha256"
  ACTIVE_ENV_SNAPSHOT="$target/environment.env"
  ACTIVE_ENV_SNAPSHOT_SHA256="$target/environment.sha256"
  DEPLOY_SUCCESS_FILE="$target/success.env"
  ACTIVE_RELEASE_MANIFEST="$target/release.manifest"
  ACTIVE_RELEASE_FORMAT=""
  ACTIVE_IMAGE_OVERRIDE=""
  ACTIVE_DATA_SNAPSHOT=""
  ACTIVE_DATA_FILES_MANIFEST=""
}

verify_active_deploy_snapshot() {
  local format_version compose_digest env_digest success_digest actual_success_digest
  local bootstrap_legacy=""

  load_active_release || return 1
  verify_active_snapshot_file \
    "$ACTIVE_COMPOSE_SNAPSHOT" "$ACTIVE_COMPOSE_SNAPSHOT_SHA256" Compose || return 1
  verify_active_snapshot_file \
    "$ACTIVE_ENV_SNAPSHOT" "$ACTIVE_ENV_SNAPSHOT_SHA256" environment || return 1
  [[ "$(stat -c '%a' "$ACTIVE_ENV_SNAPSHOT")" == 600 ]] || {
    echo "ERROR: crawler-confirmed active environment snapshot permissions are unsafe" >&2
    return 1
  }
  [[ -f "$DEPLOY_SUCCESS_FILE" && ! -L "$DEPLOY_SUCCESS_FILE" ]] || {
    echo "ERROR: crawler-confirmed release marker is unavailable or unsafe" >&2
    return 1
  }
  [[ -f "$ACTIVE_RELEASE_MANIFEST" && ! -L "$ACTIVE_RELEASE_MANIFEST" ]] || {
    echo "ERROR: crawler active-release manifest is unavailable or unsafe" >&2
    return 1
  }
  format_version="$(
    read_exact_release_value "$ACTIVE_RELEASE_MANIFEST" RELEASE_FORMAT_VERSION
  )" || return 1
  [[ "$format_version" == 1 || "$format_version" == 2 || "$format_version" == 3 ]] || {
    echo "ERROR: crawler active-release format is unsupported" >&2
    return 1
  }
  compose_digest="$(
    read_exact_release_value "$ACTIVE_RELEASE_MANIFEST" COMPOSE_SHA256
  )" || return 1
  env_digest="$(
    read_exact_release_value "$ACTIVE_RELEASE_MANIFEST" ENVIRONMENT_SHA256
  )" || return 1
  success_digest="$(
    read_exact_release_value "$ACTIVE_RELEASE_MANIFEST" SUCCESS_SHA256
  )" || return 1
  [[ "$compose_digest" =~ ^[0-9a-f]{64}$ &&
    "$env_digest" =~ ^[0-9a-f]{64}$ &&
    "$success_digest" =~ ^[0-9a-f]{64}$ ]] || {
    echo "ERROR: crawler active-release manifest contains an invalid digest" >&2
    return 1
  }
  [[ "$compose_digest" == "$(tr -d '[:space:]' <"$ACTIVE_COMPOSE_SNAPSHOT_SHA256")" &&
    "$env_digest" == "$(tr -d '[:space:]' <"$ACTIVE_ENV_SNAPSHOT_SHA256")" ]] || {
    echo "ERROR: crawler active-release manifest disagrees with its snapshots" >&2
    return 1
  }
  actual_success_digest="$(
    sha256sum "$DEPLOY_SUCCESS_FILE" | awk '{print $1}'
  )" || return 1
  [[ "$success_digest" == "$actual_success_digest" ]] || {
    echo "ERROR: crawler active-release marker failed verification" >&2
    return 1
  }

  ACTIVE_RELEASE_FORMAT="$format_version"
  if [[ "$format_version" == 2 ]]; then
    local image_override_digest actual_image_override_digest
    ACTIVE_IMAGE_OVERRIDE="$ACTIVE_RELEASE_DIR/rollback-images.override.yml"
    image_override_digest="$(
      read_exact_release_value "$ACTIVE_RELEASE_MANIFEST" IMAGE_OVERRIDE_SHA256
    )" || return 1
    bootstrap_legacy="$(
      read_exact_release_value "$ACTIVE_RELEASE_MANIFEST" BOOTSTRAP_LEGACY
    )" || return 1
    [[ "$image_override_digest" =~ ^[0-9a-f]{64}$ ]] || {
      echo "ERROR: crawler bootstrap image-override digest is invalid" >&2
      return 1
    }
    [[ "$bootstrap_legacy" == 0 || "$bootstrap_legacy" == 1 ]] || {
      echo "ERROR: crawler bootstrap generation kind is invalid" >&2
      return 1
    }
    [[ -f "$ACTIVE_IMAGE_OVERRIDE" && ! -L "$ACTIVE_IMAGE_OVERRIDE" ]] || {
      echo "ERROR: crawler bootstrap image override is unavailable or unsafe" >&2
      return 1
    }
    actual_image_override_digest="$(sha256sum "$ACTIVE_IMAGE_OVERRIDE" | awk '{print $1}')"
    [[ "$image_override_digest" == "$actual_image_override_digest" ]] || {
      echo "ERROR: crawler bootstrap image override failed verification" >&2
      return 1
    }
  fi

  if [[ "$format_version" == 3 ]]; then
    local data_files_digest data_contract data_revision
    ACTIVE_DATA_SNAPSHOT="$ACTIVE_RELEASE_DIR/data"
    ACTIVE_DATA_FILES_MANIFEST="$ACTIVE_RELEASE_DIR/data-files.sha256"
    data_files_digest="$(
      read_exact_release_value "$ACTIVE_RELEASE_MANIFEST" DATA_FILES_SHA256
    )" || return 1
    data_contract="$(
      read_exact_release_value "$ACTIVE_RELEASE_MANIFEST" DATA_CONTRACT_SHA256
    )" || return 1
    data_revision="$(
      read_exact_release_value "$ACTIVE_RELEASE_MANIFEST" DATA_REVISION
    )" || return 1
    [[ "$data_files_digest" =~ ^[0-9a-f]{64}$ && \
      "$data_contract" =~ ^[0-9a-f]{64}$ && "$data_revision" =~ ^[0-9a-f]{40}$ ]] || {
      echo "ERROR: crawler active CSV identity is invalid" >&2
      return 1
    }
    [[ "$data_contract" == "$data_files_digest" ]] || {
      echo "ERROR: crawler active data contract does not match its exact tree" >&2
      return 1
    }
    [[ -f "$ACTIVE_DATA_FILES_MANIFEST" && ! -L "$ACTIVE_DATA_FILES_MANIFEST" && \
      "$data_files_digest" == "$(sha256sum "$ACTIVE_DATA_FILES_MANIFEST" | awk '{print $1}')" ]] || {
      echo "ERROR: crawler active CSV manifest failed verification" >&2
      return 1
    }
    verify_exact_csv_tree \
      "$ACTIVE_DATA_SNAPSHOT" "$ACTIVE_DATA_FILES_MANIFEST" || return 1
    local has_image_override
    local -a image_override_digests=()
    has_image_override="$(
      read_exact_release_value "$ACTIVE_RELEASE_MANIFEST" HAS_IMAGE_OVERRIDE
    )" || return 1
    mapfile -t image_override_digests < <(
      sed -n 's/^IMAGE_OVERRIDE_SHA256=//p' "$ACTIVE_RELEASE_MANIFEST"
    )
    [[ "$has_image_override" == 0 || "$has_image_override" == 1 ]] || return 1
    if [[ "$has_image_override" == 1 ]]; then
      local image_override_digest actual_image_override_digest
      ACTIVE_IMAGE_OVERRIDE="$ACTIVE_RELEASE_DIR/rollback-images.override.yml"
      (( ${#image_override_digests[@]} == 1 )) || return 1
      image_override_digest="${image_override_digests[0]}"
      [[ "$image_override_digest" =~ ^[0-9a-f]{64}$ && \
        -f "$ACTIVE_IMAGE_OVERRIDE" && ! -L "$ACTIVE_IMAGE_OVERRIDE" ]] || return 1
      actual_image_override_digest="$(sha256sum "$ACTIVE_IMAGE_OVERRIDE" | awk '{print $1}')"
      [[ "$image_override_digest" == "$actual_image_override_digest" ]] || return 1
    else
      (( ${#image_override_digests[@]} == 0 )) || return 1
      [[ ! -e "$ACTIVE_RELEASE_DIR/rollback-images.override.yml" && \
        ! -L "$ACTIVE_RELEASE_DIR/rollback-images.override.yml" ]] || {
        echo "ERROR: crawler active release contains unattested image-override residue" >&2
        return 1
      }
    fi
  fi

  local -a release_compose_args configured_images
  local configured_image configured_images_output
  release_compose_args=(-f "$ACTIVE_COMPOSE_SNAPSHOT")
  if [[ -n "$ACTIVE_IMAGE_OVERRIDE" ]]; then
    release_compose_args+=(-f "$ACTIVE_IMAGE_OVERRIDE")
  fi
  configured_images_output="$(
    env -i \
      "PATH=${PATH:-/usr/local/bin:/usr/bin:/bin}" \
      "HOME=${HOME:-$DEPLOY_DIR}" \
      "COMPOSE_PROJECT_NAME=$COMPOSE_PROJECT_NAME" \
      docker compose --env-file "$ACTIVE_ENV_SNAPSHOT" \
        "${release_compose_args[@]}" config --images
  )" || return 1
  [[ -n "$configured_images_output" ]] || {
    echo "ERROR: crawler active release declares no service images" >&2
    return 1
  }
  mapfile -t configured_images <<<"$configured_images_output"
  (( ${#configured_images[@]} > 0 )) || {
    echo "ERROR: crawler active release declares no service images" >&2
    return 1
  }
  for configured_image in "${configured_images[@]}"; do
    [[ "$configured_image" =~ @sha256:[0-9a-f]{64}$ ]] || {
      echo "ERROR: crawler active release contains a mutable service image" >&2
      return 1
    }
  done

  local -a identity_keys=(CRAWLER_IMAGE_TAG JOBSEEK_DEPLOY_REVISION)
  if [[ "$format_version" == 1 || "$format_version" == 3 ||
    ( "$format_version" == 2 && "$bootstrap_legacy" == 0 ) ]]
  then
    identity_keys=(
      CRAWLER_IMAGE_TAG CRAWLER_IMAGE_REF BROWSER_IMAGE_REF
      JOBSEEK_DEPLOY_REVISION
    )
  fi
  local key env_value success_value
  for key in "${identity_keys[@]}"; do
    env_value="$(
      read_exact_release_value "$ACTIVE_ENV_SNAPSHOT" "$key"
    )" || return 1
    success_value="$(
      read_exact_release_value "$DEPLOY_SUCCESS_FILE" "$key"
    )" || return 1
    [[ -n "$env_value" && "$env_value" == "$success_value" ]] || {
      echo "ERROR: crawler active-release marker and environment disagree on ${key}" >&2
      return 1
    }
  done
  local runtime_contract_required=0
  if [[ "$format_version" == 3 ]]; then
    runtime_contract_required=1
  fi
  verify_runtime_contract_pair \
    "$ACTIVE_ENV_SNAPSHOT" "$DEPLOY_SUCCESS_FILE" "$runtime_contract_required" || return 1
  if [[ "$format_version" == 3 ]]; then
    env -i "$NATIVE_DEPLOY_TOOLS" release-bridge \
      "$ACTIVE_RELEASE_DIR" "$OWNER" >/dev/null || return 1
  fi
}

activate_release_generation() {
  local generation="$1"

  [[ -d "$ACTIVE_RELEASE_ROOT" && ! -L "$ACTIVE_RELEASE_ROOT" &&
    "$generation" == "$ACTIVE_RELEASE_ROOT/"* &&
    "${generation#"$ACTIVE_RELEASE_ROOT/"}" =~ ^[a-zA-Z0-9._-]+$ &&
    -d "$generation" && ! -L "$generation" ]] || return 1
  env -i "$NATIVE_DEPLOY_TOOLS" release-activate \
    "$generation" "$ACTIVE_RELEASE_POINTER" "$DEPLOY_DIR"
}

publish_legacy_success_marker() {
  local temporary

  temporary="$(mktemp "${DEPLOY_DIR}/.crawler-deploy-success-link.XXXXXX")"
  rm -f "$temporary"
  ln "$DEPLOY_SUCCESS_FILE" "$temporary"
  mv "$temporary" "$LEGACY_DEPLOY_SUCCESS_FILE"
}

publish_active_deploy_release() {
  local success_file="$1"
  local data_dir="$2"
  local data_files_manifest="$3"
  local generation compose_digest env_digest success_digest data_files_digest

  [[ ! -e "$ACTIVE_RELEASE_ROOT" ||
    ( -d "$ACTIVE_RELEASE_ROOT" && ! -L "$ACTIVE_RELEASE_ROOT" ) ]] || {
    echo "ERROR: crawler active-release generation root is unsafe" >&2
    return 1
  }
  install -d -m 0700 "$ACTIVE_RELEASE_ROOT"
  generation="$(mktemp -d "${ACTIVE_RELEASE_ROOT}/release-${JOBSEEK_DEPLOY_REVISION}.XXXXXX")"
  install -m 0644 "$DEPLOY_DIR/docker-compose.yml" "$generation/docker-compose.yml"
  install -m 0600 "$ENV_FILE" "$generation/environment.env"
  install -m 0644 "$success_file" "$generation/success.env"
  install -d -m 0755 "$generation/data"
  cp -a "$data_dir/." "$generation/data/"
  install -m 0644 "$data_files_manifest" "$generation/data-files.sha256"
  verify_exact_csv_tree "$generation/data" "$generation/data-files.sha256"
  compose_digest="$(sha256sum "$generation/docker-compose.yml" | awk '{print $1}')"
  env_digest="$(sha256sum "$generation/environment.env" | awk '{print $1}')"
  success_digest="$(sha256sum "$generation/success.env" | awk '{print $1}')"
  data_files_digest="$(sha256sum "$generation/data-files.sha256" | awk '{print $1}')"
  [[ "$data_files_digest" == "$JOBSEEK_DATA_CONTRACT_SHA256" ]] || {
    echo "ERROR: crawler image data contract changed before release publication" >&2
    return 1
  }
  printf '%s\n' "$compose_digest" >"$generation/docker-compose.sha256"
  printf '%s\n' "$env_digest" >"$generation/environment.sha256"
  printf '%s\n' \
    'RELEASE_FORMAT_VERSION=3' \
    "COMPOSE_SHA256=$compose_digest" \
    "ENVIRONMENT_SHA256=$env_digest" \
    "SUCCESS_SHA256=$success_digest" \
    "DATA_FILES_SHA256=$data_files_digest" \
    "DATA_CONTRACT_SHA256=$data_files_digest" \
    "DATA_REVISION=$JOBSEEK_DEPLOY_REVISION" \
    'HAS_IMAGE_OVERRIDE=0' \
    >"$generation/release.manifest"
  chmod 0644 \
    "$generation/docker-compose.sha256" \
    "$generation/environment.sha256" \
    "$generation/release.manifest"

  env -i "$NATIVE_DEPLOY_TOOLS" release-fsync "$generation"

  # The forward sync committed exactly this CSV tree under the board-disable
  # limit; record it so a later restore may re-apply it without a limit.
  if [[ "$(crawler_image_registry_guard "$CRAWLER_IMAGE_REF")" == guarded ]]; then
    record_guarded_publication "$GUARDED_PUBLICATION_LEDGER" "$generation"
  fi
  activate_release_generation "$generation"
  load_active_release
  verify_active_deploy_snapshot
}

prepare_forward_data_snapshot() {
  local staging_root container_id forward_contract status=0
  staging_root="$(mktemp -d "${DEPLOY_DIR}/.crawler-forward-data-${JOBSEEK_DEPLOY_REVISION}.XXXXXX")"
  FORWARD_DATA_STAGING_ROOT="$staging_root"
  FORWARD_DATA_SNAPSHOT="$staging_root/data"
  FORWARD_DATA_FILES_MANIFEST="$staging_root/data-files.sha256"
  install -d -m 0755 "$FORWARD_DATA_SNAPSHOT"
  container_id="$(docker create "$CRAWLER_IMAGE_REF")"
  if docker cp "$container_id:/app/data/." "$FORWARD_DATA_SNAPSHOT"; then
    :
  else
    status=$?
  fi
  docker rm "$container_id" >/dev/null || status=$?
  (( status == 0 )) || return "$status"
  find "$FORWARD_DATA_SNAPSHOT" -type f ! -name '*.csv' -delete
  find "$FORWARD_DATA_SNAPSHOT" -depth -type d -empty -delete
  write_exact_csv_manifest "$FORWARD_DATA_SNAPSHOT" "$FORWARD_DATA_FILES_MANIFEST"
  verify_exact_csv_tree "$FORWARD_DATA_SNAPSHOT" "$FORWARD_DATA_FILES_MANIFEST"
  forward_contract="$(sha256sum "$FORWARD_DATA_FILES_MANIFEST" | awk '{print $1}')"
  [[ "$forward_contract" == "$JOBSEEK_DATA_CONTRACT_SHA256" ]] || {
    echo "ERROR: crawler image CSV tree does not match the expected data contract" >&2
    return 1
  }
}

cleanup_forward_data_snapshot() {
  local staging_root
  [[ -n "$FORWARD_DATA_STAGING_ROOT" ]] || return 0
  staging_root="$FORWARD_DATA_STAGING_ROOT"
  [[ "$staging_root" == "$DEPLOY_DIR"/.crawler-forward-data-"$JOBSEEK_DEPLOY_REVISION".* && \
    -d "$staging_root" && ! -L "$staging_root" ]] || return 1
  rm -rf -- "$staging_root"
  FORWARD_DATA_STAGING_ROOT=""
  FORWARD_DATA_SNAPSHOT=""
  FORWARD_DATA_FILES_MANIFEST=""
}

snapshot_active_deploy_specs() {
  local snapshot_dir spec temporary source_digest snapshot_digest mode
  local presence_file
  local -a archive_entries=()
  local -A presence=()

  snapshot_dir="$(mktemp -d "${DEPLOY_DIR}/.deploy-spec.snapshot.XXXXXX")"
  for spec in "${DEPLOY_SPEC_FILES[@]}"; do
    if [[ -e "$DEPLOY_DIR/$spec" || -L "$DEPLOY_DIR/$spec" ]]; then
      [[ -f "$DEPLOY_DIR/$spec" && ! -L "$DEPLOY_DIR/$spec" ]] || {
        echo "ERROR: active deploy artifact is unsafe: ${spec}" >&2
        rm -rf "$snapshot_dir"
        return 1
      }
      source_digest="$(sha256sum "$DEPLOY_DIR/$spec" | awk '{print $1}')" || {
        rm -rf "$snapshot_dir"
        return 1
      }
      mode="$(stat -c '%a' "$DEPLOY_DIR/$spec")" || {
        rm -rf "$snapshot_dir"
        return 1
      }
      [[ "$mode" =~ ^[0-7]{3,4}$ ]] || {
        rm -rf "$snapshot_dir"
        return 1
      }
      if ! install -d "$(dirname "$snapshot_dir/$spec")" || \
        ! install -m "$mode" "$DEPLOY_DIR/$spec" "$snapshot_dir/$spec" || \
        ! chmod "$mode" "$snapshot_dir/$spec"
      then
        rm -rf "$snapshot_dir"
        return 1
      fi
      snapshot_digest="$(sha256sum "$snapshot_dir/$spec" | awk '{print $1}')" || {
        rm -rf "$snapshot_dir"
        return 1
      }
      [[ "$source_digest" == "$snapshot_digest" && \
        "$source_digest" == "$(sha256sum "$DEPLOY_DIR/$spec" | awk '{print $1}')" ]] || {
        echo "ERROR: active deploy artifact changed during snapshot: ${spec}" >&2
        rm -rf "$snapshot_dir"
        return 1
      }
      presence["$spec"]=PRESENT
    else
      presence["$spec"]=ABSENT
    fi
  done
  [[ "${presence[docker-compose.yml]}" == PRESENT ]] || {
    echo "ERROR: active deploy Compose artifact is unavailable" >&2
    rm -rf "$snapshot_dir"
    return 1
  }

  # The mutable live Compose file can differ from the crawler-confirmed active
  # release. Only the verified active snapshot is valid rollback evidence; the
  # first rollout must pre-seed it explicitly.
  if ! install -m 0644 "$ACTIVE_COMPOSE_SNAPSHOT" "$snapshot_dir/docker-compose.yml"; then
    rm -rf "$snapshot_dir"
    return 1
  fi

  presence_file="$snapshot_dir/$ROLLBACK_SPEC_PRESENCE_NAME"
  printf 'DEPLOY_SPEC_PRESENCE_FORMAT_VERSION=1\n' >"$presence_file" || {
    rm -rf "$snapshot_dir"
    return 1
  }
  archive_entries+=("$ROLLBACK_SPEC_PRESENCE_NAME")
  for spec in "${DEPLOY_SPEC_FILES[@]}"; do
    if [[ "${presence[$spec]}" == PRESENT ]]; then
      snapshot_digest="$(sha256sum "$snapshot_dir/$spec" | awk '{print $1}')" || {
        rm -rf "$snapshot_dir"
        return 1
      }
      mode="$(stat -c '%a' "$snapshot_dir/$spec")" || {
        rm -rf "$snapshot_dir"
        return 1
      }
      [[ "$snapshot_digest" =~ ^[0-9a-f]{64}$ && "$mode" =~ ^[0-7]{3,4}$ ]] || {
        rm -rf "$snapshot_dir"
        return 1
      }
      printf 'PRESENT %s %s %s\n' "$snapshot_digest" "$mode" "$spec" \
        >>"$presence_file" || {
        rm -rf "$snapshot_dir"
        return 1
      }
      archive_entries+=("$spec")
    else
      printf 'ABSENT - - %s\n' "$spec" >>"$presence_file" || {
        rm -rf "$snapshot_dir"
        return 1
      }
    fi
  done
  chmod 0600 "$presence_file"

  temporary="$(mktemp "${DEPLOY_DIR}/.deploy-spec.rollback.XXXXXX.tar")"
  if ! env -i "$NATIVE_DEPLOY_TOOLS" spec-pack \
    "$snapshot_dir" "$temporary" "${archive_entries[@]}"
  then
    rm -rf "$snapshot_dir"
    rm -f "$temporary"
    return 1
  fi
  rm -rf "$snapshot_dir"
  chmod 600 "$temporary"
  if ! mv "$temporary" "$ROLLBACK_SPEC_ARCHIVE"; then
    rm -f "$temporary"
    return 1
  fi
}

extract_verified_deploy_spec_snapshot() {
  local destination="$1"
  env -i "$NATIVE_DEPLOY_TOOLS" spec-unpack \
    "$ROLLBACK_SPEC_ARCHIVE" "$destination" "$ROLLBACK_SPEC_PRESENCE_NAME" \
    "${DEPLOY_SPEC_FILES[@]}"
}

restore_previous_deploy_specs() {
  local restore_dir spec state digest mode target

  [[ -f "$ROLLBACK_SPEC_ARCHIVE" && ! -L "$ROLLBACK_SPEC_ARCHIVE" ]] || {
    echo "ERROR: rollback deployment archive is unavailable or unsafe" >&2
    return 1
  }
  restore_dir="$(mktemp -d "${DEPLOY_DIR}/.deploy-spec.restore.XXXXXX")"
  if ! extract_verified_deploy_spec_snapshot "$restore_dir"; then
    rm -rf "$restore_dir"
    return 1
  fi
  while read -r state digest mode spec; do
    [[ "$state" == DEPLOY_SPEC_PRESENCE_FORMAT_VERSION=1 ]] && continue
    [[ "$state" == PRESENT ]] || continue
    target="$DEPLOY_DIR/$spec"
    if ! install -d "$(dirname "$target")" || \
      ! install -m "$mode" "$restore_dir/$spec" "$target" || \
      ! chmod "$mode" "$target"
    then
      rm -rf "$restore_dir"
      return 1
    fi
    [[ "$(sha256sum "$target" | awk '{print $1}')" == "$digest" && \
      "$(stat -c '%a' "$target")" == "$mode" ]] || {
      rm -rf "$restore_dir"
      return 1
    }
  done <"$restore_dir/$ROLLBACK_SPEC_PRESENCE_NAME"
  rm -rf "$restore_dir"
}

remove_previously_absent_deploy_specs() {
  local restore_dir spec state digest mode target

  [[ -f "$ROLLBACK_SPEC_ARCHIVE" && ! -L "$ROLLBACK_SPEC_ARCHIVE" ]] || return 1
  restore_dir="$(mktemp -d "${DEPLOY_DIR}/.deploy-spec.restore.XXXXXX")"
  if ! extract_verified_deploy_spec_snapshot "$restore_dir"; then
    rm -rf "$restore_dir"
    return 1
  fi
  while read -r state digest mode spec; do
    [[ "$state" == DEPLOY_SPEC_PRESENCE_FORMAT_VERSION=1 ]] && continue
    target="$DEPLOY_DIR/$spec"
    if [[ "$state" == ABSENT ]]; then
      if [[ -e "$target" || -L "$target" ]]; then
        [[ -f "$target" && ! -L "$target" ]] || {
          rm -rf "$restore_dir"
          return 1
        }
        rm -f -- "$target" || {
          rm -rf "$restore_dir"
          return 1
        }
      fi
      [[ ! -e "$target" && ! -L "$target" ]] || {
        rm -rf "$restore_dir"
        return 1
      }
    else
      [[ "$state" == PRESENT && -f "$target" && ! -L "$target" && \
        "$(sha256sum "$target" | awk '{print $1}')" == "$digest" && \
        "$(stat -c '%a' "$target")" == "$mode" ]] || {
        rm -rf "$restore_dir"
        return 1
      }
    fi
  done <"$restore_dir/$ROLLBACK_SPEC_PRESENCE_NAME"
  rm -rf "$restore_dir"
}

activate_staged_deploy_specs() {
  local mode spec

  for spec in "${DEPLOY_SPEC_FILES[@]}"; do
    case "$spec" in
      deploy.sh | deploy_helpers.sh | scripts/*.py | scripts/*.sh | scripts/crawler-deploy-tools-amd64 | scripts/crawler-deploy-tools-arm64) mode=0755 ;;
      *) mode=0644 ;;
    esac
    install -d "$(dirname "$DEPLOY_DIR/$spec")"
    install -m "$mode" "$INCOMING_DIR/$spec" "$DEPLOY_DIR/$spec"
  done
  install -m 0644 "$ROLLBACK_POOL_OVERRIDE_SOURCE" "$ROLLBACK_POOL_OVERRIDE"
}

reconciliation_wrapper_is_compatible() {
  local actual_wrapper_sha256

  [[ -x /usr/local/sbin/jobseek-reconciliation-state ]] || return 1
  [[ -r /usr/local/sbin/jobseek-crawler-reconciliation ]] || return 1
  actual_wrapper_sha256="$({
    sha256sum /usr/local/sbin/jobseek-crawler-reconciliation
  } | awk '{print $1}')"
  [[ "$actual_wrapper_sha256" == "$JOBSEEK_RECONCILIATION_WRAPPER_SHA256" ]] || return 1
  /usr/local/sbin/jobseek-reconciliation-state check \
    --expected-wrapper-sha256 "$JOBSEEK_RECONCILIATION_WRAPPER_SHA256" \
    >/dev/null 2>&1 || return 1
  systemctl is-enabled --quiet jobseek-crawler-reconciliation.timer || return 1
  systemctl is-active --quiet jobseek-crawler-reconciliation.timer || return 1
}

ensure_reconciliation_wrapper_compatible() {
  local deadline=$((SECONDS + ${RECONCILIATION_COMPAT_WAIT_SECONDS:-1200}))

  while (( SECONDS < deadline )); do
    if reconciliation_wrapper_is_compatible; then
      echo "Installed reconciliation wrapper matches the required contract" >&2
      return 0
    fi
    echo "Waiting for the compatible reconciliation host wrapper" >&2
    sleep 10
  done

  echo "ERROR: compatible reconciliation host wrapper was not installed before timeout" >&2
  return 1
}

configure_rollback_compose_contract() {
  local compose_file_count compose_file_value compose_files expected services service
  local has_native=0 has_legacy_processors=0
  local -a discovery_args

  [[ -f "$ENV_FILE" && ! -L "$ENV_FILE" ]] || {
    echo "ERROR: restored rollback environment is unavailable or unsafe" >&2
    return 1
  }
  [[ -f "$DEPLOY_DIR/docker-compose.yml" && ! -L "$DEPLOY_DIR/docker-compose.yml" ]] || {
    echo "ERROR: restored rollback Compose file is unavailable or unsafe" >&2
    return 1
  }
  [[ -f "$ROLLBACK_POOL_OVERRIDE" && ! -L "$ROLLBACK_POOL_OVERRIDE" ]] || {
    echo "ERROR: rollback pool-budget override is unavailable or unsafe" >&2
    return 1
  }
  if [[ -n "${ROLLBACK_ACTIVE_IMAGE_OVERRIDE:-}" &&
    ( ! -f "$ROLLBACK_ACTIVE_IMAGE_OVERRIDE" || -L "$ROLLBACK_ACTIVE_IMAGE_OVERRIDE" ) ]]
  then
    echo "ERROR: rollback image-identity override is unavailable or unsafe" >&2
    return 1
  fi

  compose_files="$DEPLOY_DIR/docker-compose.yml"
  if [[ -n "${ROLLBACK_ACTIVE_IMAGE_OVERRIDE:-}" ]]; then
    compose_files+="${compose_files:+:}$ROLLBACK_ACTIVE_IMAGE_OVERRIDE"
  fi
  discovery_args=(-f "$DEPLOY_DIR/docker-compose.yml")
  if [[ -n "${ROLLBACK_ACTIVE_IMAGE_OVERRIDE:-}" ]]; then
    discovery_args+=(-f "$ROLLBACK_ACTIVE_IMAGE_OVERRIDE")
  fi
  services="$(env -i "PATH=$PATH" "HOME=${HOME:-$DEPLOY_DIR}" \
    "COMPOSE_PROJECT_NAME=$COMPOSE_PROJECT_NAME" docker compose \
    --env-file "$ENV_FILE" "${discovery_args[@]}" config --services)" || return 1
  while IFS= read -r service; do
    case "$service" in
      ordinary-go) has_native=1 ;;
      worker-2|worker-3|browser-1) has_legacy_processors=1 ;;
    esac
  done <<<"$services"
  ROLLBACK_USE_POOL_OVERRIDE=1
  if (( has_native && ! has_legacy_processors )); then
    # Native-only specs already declare the same bounded pools. The legacy
    # override would recreate removed services without image definitions.
    ROLLBACK_USE_POOL_OVERRIDE=0
  else
    compose_files+="${compose_files:+:}$ROLLBACK_POOL_OVERRIDE"
  fi
  expected="COMPOSE_FILE=$compose_files"
  compose_file_count="$(grep -Ec '^COMPOSE_FILE=' "$ENV_FILE" || true)"
  compose_file_value="$(grep -E '^COMPOSE_FILE=' "$ENV_FILE" || true)"
  if ((compose_file_count == 0)); then
    printf '%s\n' "$expected" >>"$ENV_FILE" || return 1
  elif ((compose_file_count != 1)) || [[ "$compose_file_value" != "$expected" ]]; then
    echo "ERROR: restored rollback environment has an unexpected Compose contract" >&2
    return 1
  fi
  chmod 600 "$ENV_FILE"
}

rollback_compose() {
  local -a compose_args
  local -a clean_environment=(
    "PATH=${PATH:-/usr/local/bin:/usr/bin:/bin}"
    "HOME=${HOME:-$DEPLOY_DIR}"
    "COMPOSE_PROJECT_NAME=$COMPOSE_PROJECT_NAME"
  )

  # Compose gives process variables precedence over the restored env file.
  # Run rollback in a clean environment so the failed release tag and every
  # other current SSH input cannot override the previous deployment contract.
  compose_args=(-f "$DEPLOY_DIR/docker-compose.yml")
  if [[ -n "${ROLLBACK_ACTIVE_IMAGE_OVERRIDE:-}" ]]; then
    compose_args+=(-f "$ROLLBACK_ACTIVE_IMAGE_OVERRIDE")
  fi
  if [[ "${ROLLBACK_USE_POOL_OVERRIDE:-1}" == 1 ]]; then
    compose_args+=(-f "$ROLLBACK_POOL_OVERRIDE")
  fi
  if [[ -n "${DOCKER_CONFIG:-}" ]]; then
    clean_environment+=("DOCKER_CONFIG=$DOCKER_CONFIG")
  fi
  if [[ -n "${ROLLBACK_SYNC_WEB_DATABASE_URL:-}" ]]; then
    clean_environment+=("WEB_DATABASE_URL=$ROLLBACK_SYNC_WEB_DATABASE_URL")
  fi
  env -i "${clean_environment[@]}" \
    docker compose \
    --env-file "$ENV_FILE" \
    "${compose_args[@]}" \
    "$@"
}

candidate_compose() {
  # The first failure can occur before the candidate credential path reaches
  # .env. A non-existent placeholder is sufficient for Compose service
  # discovery and stop; it is never used to create or start a container.
  LIGHTPANDA_B0_CREDENTIAL_DIR="${LIGHTPANDA_B0_CREDENTIAL_DIR:-/run/nonexistent-lightpanda-claimant}" \
    docker compose --env-file "$ENV_FILE" -f "$DEPLOY_DIR/docker-compose.yml" "$@"
}

candidate_compose_defines_service() {
  local expected="$1" service services
  services="$(candidate_compose config --services 2>/dev/null)" || return 2
  while IFS= read -r service; do
    [[ "$service" == "$expected" ]] && return 0
  done <<<"$services"
  return 1
}

rollback_compose_defines_service() {
  local expected="$1" service services
  services="$(rollback_compose config --services 2>/dev/null)" || return 2
  while IFS= read -r service; do
    [[ "$service" == "$expected" ]] && return 0
  done <<<"$services"
  return 1
}

repair_umantis_identity_cutover() {
  local operation_label="$1"
  local park_monitors="${2:-0}"
  local -a command_args=(go-typesense-exporter --repair-umantis-identity-cutover)
  [[ "$park_monitors" != 1 ]] || command_args+=(--park-monitors)

  docker run --rm \
    -e LOCAL_DATABASE_URL \
    -e REDIS_URL \
    -e CRAWLER_DB_ROLE="$operation_label" \
    -e CRAWLER_DB_POOL_MIN=0 \
    -e CRAWLER_DB_POOL_MAX=4 \
    --network host \
    "${MAINTENANCE_PROVENANCE_LABELS[@]}" \
    --label "com.docker.compose.service=${operation_label}" \
    "$CRAWLER_IMAGE_REF" \
    "${command_args[@]}"
}

drain_expired_worker_leases() {
  docker run --rm -e LOCAL_DATABASE_URL -e REDIS_URL \
    --network host "${MAINTENANCE_PROVENANCE_LABELS[@]}" \
    --label "com.docker.compose.service=$1" \
    "$CRAWLER_IMAGE_REF" go-typesense-exporter --drain-expired-leases
}

repair_default_missing_schedules() {
  [[ "$CRAWLER_RUNTIME_BACKEND" == go ]] || return 0
  local phase="${1:-apply}"
  local -a arguments=(--redis-capacity repair-missing --limit 50000)
  case "$phase" in
    inspect) ;;
    apply) arguments+=(--apply) ;;
    *) echo "ERROR: missing schedule phase is invalid" >&2; return 1 ;;
  esac
  docker run --rm -e LOCAL_DATABASE_URL -e REDIS_URL \
    -e CRAWLER_DB_ROLE=deploy-missing-schedules \
    -e CRAWLER_DB_POOL_MIN=0 -e CRAWLER_DB_POOL_MAX=1 \
    -v jobseek-lightpanda-b0-producer-socket:/run/jobseek-lightpanda-producer:ro \
    --network host "${MAINTENANCE_PROVENANCE_LABELS[@]}" \
    --label "com.docker.compose.service=deploy-missing-schedules-$phase" \
    "$CRAWLER_IMAGE_REF" go-typesense-exporter "${arguments[@]}"
}

# Native maintenance is independent of Compose's processing-service lifecycle.
# Compose run can synthesize links to existing project containers even for a
# host-networked one-off. Use the authenticated generation's exact image, data
# and required credentials, as standalone CSV maintenance does. Never shadow
# DEPLOY_DIR/ENV_FILE: an ERR or EXIT trap must still restore the real host root.
previous_native_maintenance() {
  local maintenance_release="$1" maintenance_operation="$2"
  local maintenance_env maintenance_image maintenance_key maintenance_value
  local -a maintenance_keys=(LOCAL_DATABASE_URL)
  local -a maintenance_command maintenance_mounts maintenance_options=()
  local -a maintenance_process_environment=(
    "PATH=${PATH:-/usr/local/bin:/usr/bin:/bin}"
    "HOME=${HOME:-/home/deploy}"
    "REDIS_URL=redis://localhost:6379/0"
  )

  maintenance_env="$maintenance_release/environment.env"
  [[ -d "$maintenance_release" && ! -L "$maintenance_release" && \
     -f "$maintenance_env" && ! -L "$maintenance_env" && \
     -f "$maintenance_release/docker-compose.yml" && ! -L "$maintenance_release/docker-compose.yml" && \
     -d "$maintenance_release/data" && ! -L "$maintenance_release/data" ]] || {
    echo "ERROR: previous native maintenance evidence is unsafe" >&2
    return 1
  }
  env -i "$NATIVE_DEPLOY_TOOLS" release-bridge "$maintenance_release" "$OWNER" >/dev/null || return 1
  maintenance_image="$(read_exact_release_value "$maintenance_env" CRAWLER_IMAGE_REF)" || return 1
  [[ "$maintenance_image" =~ ^ghcr\.io/${OWNER}/jobseek-crawler@sha256:[0-9a-f]{64}$ ]] || {
    echo "ERROR: previous native maintenance image is invalid" >&2
    return 1
  }
  maintenance_mounts=(-v "$maintenance_release/data:/app/data:ro")
  case "$maintenance_operation" in
    inspect)
      maintenance_command=(--redis-capacity repair-missing --limit 50000)
      maintenance_mounts+=(-v jobseek-lightpanda-b0-producer-socket:/run/jobseek-lightpanda-producer:ro)
      maintenance_options+=(-e CRAWLER_DB_ROLE=deploy-missing-schedules-inspect -e CRAWLER_DB_POOL_MAX=1)
      ;;
    sync)
      maintenance_keys+=(TYPESENSE_HOST TYPESENSE_PORT TYPESENSE_PROTOCOL TYPESENSE_OPERATIONS_KEY)
      maintenance_command=(--sync-registry --require-native)
      # A rollback re-applies the prior generation. Only a generation that a
      # guarded sync published is restored without the board-disable limit.
      if [[ "$(crawler_image_registry_guard "$maintenance_image")" == guarded ]] && \
        guarded_publication_restorable "$GUARDED_PUBLICATION_LEDGER" "$maintenance_release"; then
        maintenance_command+=(--restore)
      fi
      maintenance_options+=(-e CRAWLER_DB_ROLE=rollback-sync -e CRAWLER_DB_POOL_MAX=4)
      ;;
    *) echo "ERROR: previous native maintenance operation is invalid" >&2; return 1 ;;
  esac
  for maintenance_key in "${maintenance_keys[@]}"; do
    maintenance_value="$(read_exact_release_value "$maintenance_env" "$maintenance_key")" || return 1
    [[ -n "$maintenance_value" ]] || {
      echo "ERROR: previous native maintenance variable is empty" >&2
      return 1
    }
    maintenance_process_environment+=("$maintenance_key=$maintenance_value")
    maintenance_options+=(-e "$maintenance_key")
  done
  if [[ -n "${DOCKER_CONFIG:-}" ]]; then
    maintenance_process_environment+=("DOCKER_CONFIG=$DOCKER_CONFIG")
  fi
  env -i "${maintenance_process_environment[@]}" docker run --rm \
    --network host --init --cpus 1 --memory 1g \
    --entrypoint /usr/local/bin/go-typesense-exporter \
    -e REDIS_URL -e CRAWLER_DB_POOL_MIN=0 -e CRAWLER_DB_POOL_IDLE_SECONDS=60 \
    "${maintenance_options[@]}" "${maintenance_mounts[@]}" \
    "${MAINTENANCE_PROVENANCE_LABELS[@]}" \
    --label "com.docker.compose.service=deploy-previous-$maintenance_operation" \
    "$maintenance_image" "${maintenance_command[@]}"
}

# Inspect before migration with the previous immutable Go release. The later
# repair still opens its own current snapshot and rechecks every write guard.
inspect_default_missing_schedules() {
  [[ "$CRAWLER_RUNTIME_BACKEND" == go ]] || return 0
  previous_native_maintenance "$ROLLBACK_ACTIVE_RELEASE_TARGET" inspect
}

repair_worker_route_cutover() {
  # Full writer quiescence precedes this command in both directions. Recover
  # expired opaque attempts with the existing SQL receipt/Redis CAS protocol;
  # never erase live tokens or move them between provider lanes.
  docker run --rm -e LOCAL_DATABASE_URL -e REDIS_URL \
    --network host "${MAINTENANCE_PROVENANCE_LABELS[@]}" \
    --label "com.docker.compose.service=$1-reap-expired" \
    "$CRAWLER_IMAGE_REF" go-typesense-exporter --drain-expired-leases || return $?
  docker run --rm -e LOCAL_DATABASE_URL -e REDIS_URL \
    -e CRAWLER_DB_ROLE="$1" --network host \
    "${MAINTENANCE_PROVENANCE_LABELS[@]}" \
    --label "com.docker.compose.service=$1" \
    "$CRAWLER_IMAGE_REF" go-typesense-exporter --repair-worker-route-cutover
}

# The first Go-only rollout advances the existing routing fence after writer
# quiescence. Later Go rollouts retain the verified epoch so the exact prior
# environment remains usable by full cold rollback.
prepare_default_go_epoch() {
  [[ "$CRAWLER_RUNTIME_BACKEND" == go ]] || return 0
  local previous_image previous_backend epoch_record epoch temporary
  previous_image="$(read_exact_release_value "$ROLLBACK_ENV_FILE" CRAWLER_IMAGE_REF)" || return 1
  previous_backend="$(crawler_image_runtime_backend "$previous_image")" || return 1
  if [[ "$previous_backend" == go ]]; then
    epoch="$(read_exact_release_value "$ROLLBACK_ENV_FILE" ORDINARY_OWNERSHIP_ROUTING_EPOCH)" || return 1
    [[ "$epoch" =~ ^[1-9][0-9]{0,12}$ ]] || return 1
    epoch_record="$(docker run --rm -e LOCAL_DATABASE_URL \
      -e CRAWLER_DB_ROLE=deploy-default-go-epoch \
      -e "LIGHTPANDA_B0_ROUTING_EPOCH=$epoch" --network host \
      "${MAINTENANCE_PROVENANCE_LABELS[@]}" \
      --label com.docker.compose.service=deploy-default-go-epoch \
      "$CRAWLER_IMAGE_REF" go-typesense-exporter --b0-epoch attest-epoch)" || return 1
    [[ "$epoch_record" == "{\"current\":true,\"routing_epoch\":$epoch}" ]] || return 1
  else
    epoch_record="$(docker run --rm -e LOCAL_DATABASE_URL \
      -e CRAWLER_DB_ROLE=deploy-default-go-epoch --network host \
      "${MAINTENANCE_PROVENANCE_LABELS[@]}" \
      --label com.docker.compose.service=deploy-default-go-epoch \
      "$CRAWLER_IMAGE_REF" go-typesense-exporter --b0-epoch reserve-epoch)" || return 1
    [[ "$epoch_record" =~ ^\{\"routing_epoch\":([1-9][0-9]{0,12})\}$ ]] || return 1
    epoch="${BASH_REMATCH[1]}"
  fi
  temporary="$(mktemp "${ENV_FILE}.native-epoch.XXXXXX")" || return 1
  if ! awk -v epoch="$epoch" '
    /^ORDINARY_OWNERSHIP_ROUTING_EPOCH=/ {count++; print "ORDINARY_OWNERSHIP_ROUTING_EPOCH=" epoch; next}
    {print}
    END {if (count != 1) exit 1}
  ' "$ENV_FILE" >"$temporary"; then
    rm -f "$temporary"
    return 1
  fi
  chmod 600 "$temporary"
  mv "$temporary" "$ENV_FILE"
}

rollback_sync_previous_config() {
  local crawler_ref status
  crawler_ref="$(read_exact_release_value "$ENV_FILE" CRAWLER_IMAGE_REF)" || return 1
  [[ "$crawler_ref" =~ ^ghcr\.io/${OWNER}/jobseek-crawler@sha256:[0-9a-f]{64}$ ]] || {
    echo "ERROR: restored crawler image identity is invalid for config rollback" >&2
    return 1
  }
  [[ "$(crawler_image_maintenance_backend "$crawler_ref")" == native && \
     "$(crawler_image_runtime_backend "$crawler_ref")" == go ]] || {
    echo "ERROR: rollback requires the immutable native Go release" >&2
    return 1
  }
  if [[ "${ACTIVE_RELEASE_FORMAT:-}" == 3 ]]; then
    verify_exact_csv_tree "${ACTIVE_DATA_SNAPSHOT:-}" "${ACTIVE_DATA_FILES_MANIFEST:-}"
  else
    echo "ERROR: exact previous CSV rollback evidence is unavailable" >&2
    return 1
  fi
  if drain_expired_worker_leases rollback-pre-sync-reap && \
    previous_native_maintenance "$ROLLBACK_ACTIVE_RELEASE_TARGET" sync && \
    repair_umantis_identity_cutover rollback-umantis-identity-cutover \
      0 native && \
    repair_worker_route_cutover rollback-worker-route-cutover
  then
    status=0
  else
    status=$?
  fi
  ROLLBACK_SYNC_WEB_DATABASE_URL=""
  if (( status != 0 )); then
    echo "ERROR: previous crawler configuration could not be restored" >&2
    return "$status"
  fi
}

rollback_compose_service_ready() {
  local service="$1"
  local container_id state health

  container_id="$(rollback_compose ps -q "$service" 2>/dev/null)" || return 1
  [[ -n "$container_id" && "$(wc -w <<<"$container_id")" -eq 1 ]] || return 1
  state="$(docker inspect -f '{{.State.Status}}' "$container_id" 2>/dev/null)" || return 1
  [[ "$state" == "running" ]] || return 1
  health="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$container_id" 2>/dev/null)" || return 1
  if [[ "$service" == "lightpanda-claimant" ]]; then
    [[ "$health" == "healthy" ]] || return 1
  else
    [[ "$health" == "none" || "$health" == "healthy" ]] || return 1
  fi
  if [[ "$service" == "alloy" ]]; then
    curl --fail --silent --show-error --max-time 2 \
      http://127.0.0.1:12346/-/ready >/dev/null
  fi
}

wait_for_rollback_core_services() {
  local services=(redis worker-1 worker-2 worker-3 browser-1 exporter drain alloy)
  # The restored env is authenticated by the selected release generation.
  # Releases before the native topology field use the legacy service set.
  local restored_backend
  restored_backend="$(sed -n 's/^CRAWLER_RUNTIME_BACKEND=//p' "$ENV_FILE")" || return 1
  case "$restored_backend" in
    go) services=(redis ordinary-go lease-reaper exporter drain alloy) ;;
    ''|legacy) ;;
    *) echo "ERROR: restored runtime topology is invalid" >&2; return 1 ;;
  esac
  local deadline=$((SECONDS + ${ROLLBACK_HEALTH_TIMEOUT_SECONDS:-180}))
  local service
  local missing=()

  while ((SECONDS < deadline)); do
    missing=()
    for service in "${services[@]}"; do
      if ! rollback_compose_service_ready "$service"; then
        missing+=("$service")
      fi
    done
    if ((${#missing[@]} == 0)); then
      return 0
    fi
    echo "Waiting for rollback services to become ready: ${missing[*]}" >&2
    sleep 5
  done

  echo "ERROR: rollback services did not become ready: ${missing[*]}" >&2
  rollback_compose ps >&2 || true
  return 1
}

wait_for_rollback_claimant() {
  local deadline=$((SECONDS + ${ROLLBACK_HEALTH_TIMEOUT_SECONDS:-180}))

  while ((SECONDS < deadline)); do
    if rollback_compose_service_ready lightpanda-claimant; then
      return 0
    fi
    echo "Waiting for rollback service to become ready: lightpanda-claimant" >&2
    sleep 5
  done
  echo "ERROR: rollback claimant did not become ready" >&2
  rollback_compose ps lightpanda-claimant >&2 || true
  return 1
}

verify_rollback_claimant_image() {
  local container_id expected_ref actual_ref

  expected_ref="$(read_exact_release_value "$ENV_FILE" CRAWLER_IMAGE_REF)" || return 1
  [[ "$expected_ref" =~ ^ghcr\.io/${OWNER}/jobseek-crawler@sha256:[0-9a-f]{64}$ ]] || return 1
  container_id="$(rollback_compose ps -q lightpanda-claimant 2>/dev/null)" || return 1
  [[ -n "$container_id" && "$(wc -w <<<"$container_id")" -eq 1 ]] || return 1
  actual_ref="$(docker inspect --format '{{.Config.Image}}' "$container_id")" || return 1
  [[ "$actual_ref" == "$expected_ref" ]]
}

rollback_deploy() {
  local exit_code="${1:-1}"
  local command_status=0
  local rollback_status=0
  local quiesce_complete=0
  local release_restore_complete=0
  local env_restore_complete=0
  local spec_restore_complete=0
  local spec_absence_restore_complete=0
  local bounded_contract_persisted=0
  local config_restore_complete=0
  local rollback_stack_started=0
  local candidate_claimant_quiesced=0
  local rollback_claimant_defined=0
  local service_discovery_status=0
  local -a rollback_stack_services=(
    redis worker-1 worker-2 worker-3 browser-1 exporter drain alloy
  )

  trap - ERR EXIT HUP INT TERM
  if declare -F cleanup_ghcr_docker_config_on_exit >/dev/null; then
    trap 'cleanup_ghcr_docker_config_on_exit $?' EXIT
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM
  fi
  if (( ! ROLLBACK_ARMED || ROLLBACK_RUNNING )); then
    exit "$exit_code"
  fi
  ROLLBACK_RUNNING=1
  set +e
  # Rollback can run for minutes. Destroy the private-key transport before any
  # recovery work instead of waiting for the rollback process to exit.
  command_status=0
  if [[ -n "${CLAIMANT_CREDENTIAL_ARCHIVE:-}" ]]; then
    cleanup_claimant_credential_archive
    command_status=$?
  fi
  if ((command_status != 0)); then
    rollback_status=$command_status
  fi
  echo "Restoring crawler containers on previous image" >&2

  cd "$DEPLOY_DIR"
  command_status=$?
  if ((command_status != 0)); then
    rollback_status=$command_status
  else
    candidate_compose_defines_service lightpanda-claimant
    service_discovery_status=$?
    if ((service_discovery_status == 0)); then
      stop_crawler_services 30 lightpanda-claimant
      command_status=$?
      if ((command_status == 0)); then
        candidate_claimant_quiesced=1
      fi
    elif ((service_discovery_status == 1)); then
      candidate_claimant_quiesced=1
      command_status=0
    else
      echo "ERROR: candidate claimant service discovery failed" >&2
      command_status=$service_discovery_status
    fi
    if ((command_status != 0 && rollback_status == 0)); then
      rollback_status=$command_status
    fi
    # Stop every local-PostgreSQL crawler owner before restoring the archived
    # spec. Starting old and new generations together would violate the same
    # budget that this rollback is responsible for preserving.
    stop_crawler_services 60 worker-1 worker-2 worker-3 browser-1 ordinary-go lease-reaper exporter drain
    command_status=$?
    if ((command_status == 0 && candidate_claimant_quiesced)); then
      quiesce_complete=1
    fi
  fi
  if ((command_status != 0 && rollback_status == 0)); then
    rollback_status=$command_status
  fi

  if [[ -n "$ROLLBACK_ACTIVE_RELEASE_TARGET" ]]; then
    activate_release_generation "$ROLLBACK_ACTIVE_RELEASE_TARGET"
    command_status=$?
    if ((command_status == 0)); then
      verify_active_deploy_snapshot
      command_status=$?
    fi
  else
    echo "ERROR: crawler rollback release generation is unavailable" >&2
    command_status=1
  fi
  if ((command_status == 0)); then
    release_restore_complete=1
  elif ((rollback_status == 0)); then
    rollback_status=$command_status
  fi

  if ((ENV_FILE_WAS_PRESENT)); then
    if [[ -f "$ROLLBACK_ENV_FILE" && ! -L "$ROLLBACK_ENV_FILE" ]]; then
      mv "$ROLLBACK_ENV_FILE" "$ENV_FILE"
      command_status=$?
      if ((command_status == 0)); then
        chmod 600 "$ENV_FILE"
        command_status=$?
      fi
    else
      echo "ERROR: rollback environment snapshot is unavailable or unsafe" >&2
      command_status=1
    fi
  else
    rm -f "$ENV_FILE"
    command_status=$?
  fi
  if ((command_status == 0)); then
    env_restore_complete=1
  fi
  if ((command_status != 0 && rollback_status == 0)); then
    rollback_status=$command_status
  fi

  restore_previous_deploy_specs
  command_status=$?
  if ((command_status == 0)); then
    spec_restore_complete=1
  fi
  if ((command_status != 0 && rollback_status == 0)); then
    rollback_status=$command_status
  fi

  # Persist the bounded old-stack contract whenever both authoritative
  # rollback inputs were restored, even if quiescing returned nonzero. A
  # partial stop must prevent restart, but it must not leave later operator
  # recovery pointed at the unbounded pre-budget Compose contract.
  if ((env_restore_complete && spec_restore_complete)); then
    configure_rollback_compose_contract
    command_status=$?
    if ((command_status == 0)); then
      bounded_contract_persisted=1
    elif ((rollback_status == 0)); then
      rollback_status=$command_status
    fi
  fi
  if (( ! quiesce_complete && bounded_contract_persisted )); then
    echo "ERROR: rollback quiesce was incomplete; bounded old-stack contract persisted but restart skipped" >&2
  fi
  if ((quiesce_complete && release_restore_complete && env_restore_complete && spec_restore_complete && bounded_contract_persisted)); then
    if (( ${MIGRATION_CUTOVER_REACHED:-0} || ${FORWARD_SYNC_STARTED:-0} )); then
      rollback_sync_previous_config
      command_status=$?
      if ((command_status != 0 && rollback_status == 0)); then
        rollback_status=$command_status
      elif ((command_status == 0)); then
        config_restore_complete=1
      fi
    else
      config_restore_complete=1
    fi
  fi
  if (( ! config_restore_complete && (${MIGRATION_CUTOVER_REACHED:-0} || ${FORWARD_SYNC_STARTED:-0}) )); then
    echo "ERROR: rollback config restore was incomplete; old stack restart skipped" >&2
  fi
  if ((quiesce_complete && release_restore_complete && env_restore_complete && spec_restore_complete && bounded_contract_persisted && config_restore_complete)); then
    local restored_backend
    restored_backend="$(sed -n 's/^CRAWLER_RUNTIME_BACKEND=//p' "$ENV_FILE")"
    command_status=$?
    case "$restored_backend" in
      ''|legacy|go) ;;
      *) command_status=1 ;;
    esac
    if ((command_status != 0)); then
      rollback_status=$command_status
      service_discovery_status=$command_status
    elif [[ "$restored_backend" == go ]]; then
      rollback_stack_services=(redis ordinary-go lease-reaper exporter drain alloy)
      service_discovery_status=1
    else
      rollback_compose_defines_service lightpanda-claimant
      service_discovery_status=$?
    fi
    if ((service_discovery_status == 0)); then
      rollback_stack_services+=(lightpanda-claimant)
      rollback_claimant_defined=1
    elif ((service_discovery_status != 1)); then
      echo "ERROR: rollback claimant service discovery failed" >&2
      if ((rollback_status == 0)); then
        rollback_status=$service_discovery_status
      fi
    fi
    # Start only the crawler-owned services. Historical Murmur containers are
    # intentionally left stopped and untouched; --remove-orphans would delete
    # them after the paused integration left this Compose project.
    if ((rollback_status == 0)); then
      rollback_compose up -d "${rollback_stack_services[@]}"
      command_status=$?
      if ((command_status == 0)); then
        rollback_stack_started=1
      else
        rollback_status=$command_status
      fi
    fi
  fi
  if ((rollback_stack_started)); then
    wait_for_rollback_core_services
    command_status=$?
    if ((command_status != 0 && rollback_status == 0)); then
      rollback_status=$command_status
    fi
    if ((rollback_claimant_defined)); then
      wait_for_rollback_claimant
      command_status=$?
      if ((command_status != 0 && rollback_status == 0)); then
        rollback_status=$command_status
      fi
      if ((command_status == 0)); then
        verify_rollback_claimant_image
        command_status=$?
        if ((command_status != 0 && rollback_status == 0)); then
          rollback_status=$command_status
        fi
      fi
    fi
  fi

  if ((rollback_status == 0)); then
    verify_active_deploy_snapshot
    command_status=$?
    if ((command_status != 0)); then
      echo "ERROR: crawler rollback release generation failed final verification" >&2
      rollback_status=$command_status
    fi
  fi
  # Keep newly introduced artifacts (notably the bridge verifier) available
  # through release verification and exact CSV rollback. Only then commit the
  # previous presence set by deleting files that did not exist before rollout.
  remove_previously_absent_deploy_specs
  command_status=$?
  if ((command_status == 0)); then
    spec_absence_restore_complete=1
  elif ((rollback_status == 0)); then
    rollback_status=$command_status
  fi
  BRIDGE_VERIFIER="$STAGED_BRIDGE_VERIFIER"
  export JOBSEEK_BRIDGE_VERIFIER="$STAGED_BRIDGE_VERIFIER"
  if declare -F cleanup_forward_data_snapshot >/dev/null; then
    cleanup_forward_data_snapshot
    command_status=$?
    if ((command_status != 0 && rollback_status == 0)); then
      rollback_status=$command_status
    fi
  fi
  if ((rollback_status == 0)); then
    publish_legacy_success_marker || {
      echo "WARNING: crawler rollback could not refresh its legacy release marker" >&2
    }
  fi
  if ((rollback_status != 0)); then
    echo "ERROR: retaining the last verified crawler snapshot after rollback failure" >&2
  fi
  if (( ! spec_absence_restore_complete )); then
    echo "ERROR: rollback could not restore the previous deploy-artifact presence set" >&2
  fi

  stop_maintenance_window
  ROLLBACK_ARMED=0
  if ((rollback_status == 0)); then
    rm -f "$ROLLBACK_ENV_FILE" "$ROLLBACK_SPEC_ARCHIVE"
    command_status=$?
    if ((command_status != 0)); then
      echo "WARNING: crawler rollback could not remove temporary snapshots" >&2
    fi
  fi
  if ((rollback_status != 0)); then
    echo "ERROR: crawler rollback failed with status ${rollback_status}" >&2
    exit "$rollback_status"
  fi
  echo "Crawler rollback restored the previous image with bounded PostgreSQL pools" >&2
  exit "$exit_code"
}

arm_deploy_rollback() {
  ROLLBACK_ARMED=1
  trap 'rollback_deploy $?' ERR
  trap 'rollback_deploy $?' EXIT
  trap 'rollback_deploy 129' HUP
  trap 'rollback_deploy 130' INT
  trap 'rollback_deploy 143' TERM
}

disarm_deploy_rollback() {
  ROLLBACK_ARMED=0
  if [[ -n "${CLAIMANT_CREDENTIAL_ARCHIVE:-}" ]]; then
    cleanup_claimant_credential_archive
  fi
  cleanup_ghcr_docker_config
  trap - ERR EXIT HUP INT TERM
}

compose_service_ready() {
  local service="$1"
  local container_id state health

  container_id="$(docker compose ps -q "$service" 2>/dev/null || true)"
  if [[ -z "$container_id" ]]; then
    return 1
  fi

  state="$(docker inspect -f '{{.State.Status}}' "$container_id" 2>/dev/null || true)"
  if [[ "$state" != "running" ]]; then
    return 1
  fi

  health="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$container_id" 2>/dev/null || true)"
  if [[ "$service" == "lightpanda-claimant" ]]; then
    [[ "$health" == "healthy" ]] || return 1
  else
    [[ "$health" == "none" || "$health" == "healthy" ]] || return 1
  fi
  if [[ "$service" == "alloy" ]]; then
    curl --fail --silent --show-error --max-time 2 \
      http://127.0.0.1:12346/-/ready >/dev/null
  fi
}

wait_for_core_services() {
  local services=("${CRAWLER_STACK_SERVICES[@]}")
  local deadline=$((SECONDS + 180))
  local missing=()

  while (( SECONDS < deadline )); do
    missing=()
    for service in "${services[@]}"; do
      if ! compose_service_ready "$service"; then
        missing+=("$service")
      fi
    done

    if [[ ${#missing[@]} -eq 0 ]]; then
      return 0
    fi

    echo "Waiting for services to become ready: ${missing[*]}" >&2
    sleep 5
  done

  echo "ERROR: services did not become ready: ${missing[*]}" >&2
  docker compose ps >&2 || true
  return 1
}

normalize_alloy_state_volume() {
  local volume_name="$1"

  # The long-running collector is explicit root with every capability dropped.
  # Make it the volume owner so it can write its WAL/cursors without relying on
  # CAP_DAC_OVERRIDE. The helper is pinned, networkless, and exits immediately.
  docker run --rm --network none --user 0:0 \
    "${MAINTENANCE_PROVENANCE_LABELS[@]}" \
    --label com.docker.compose.service=deploy-alloy-state \
    -v "${volume_name}:/data-alloy" \
    --entrypoint sh "$ALLOY_IMAGE" \
    -c 'chown -R 0:0 /data-alloy && chmod 0700 /data-alloy'
}

prepare_alloy_state_volume() {
  local volume_name="${COMPOSE_PROJECT_NAME}_alloy-data"
  local marker="/data-alloy/.jobseek-persistent-state"
  local alloy_container marker_status state state_volume staging

  docker volume create "$volume_name" >/dev/null
  alloy_container="$(docker compose ps -aq alloy 2>/dev/null || true)"
  state=""
  state_volume=""
  if [[ -n "$alloy_container" ]]; then
    state="$(docker inspect -f '{{.State.Status}}' "$alloy_container" 2>/dev/null || true)"
    state_volume="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data-alloy"}}{{.Name}}{{end}}{{end}}' "$alloy_container" 2>/dev/null || true)"
  fi

  # Fast path for every deploy after the migration. The marker lives in the
  # named volume, so force-recreating Alloy below cannot erase it or the
  # Docker-source positions stored beside it.
  marker_status="$(docker run --rm --network none --user 0:0 \
    "${MAINTENANCE_PROVENANCE_LABELS[@]}" \
    --label com.docker.compose.service=deploy-alloy-state \
    -v "${volume_name}:/data-alloy" \
    --entrypoint sh "$ALLOY_IMAGE" \
    -c "if test -f '${marker}'; then echo present; else echo missing; fi")"
  if [[ "$marker_status" == "present" ]]; then
    echo "Alloy state volume already initialized: ${volume_name}" >&2
    if [[ "$state" != "running" || "$state_volume" != "$volume_name" ]]; then
      # A prior deploy may have prepared the volume and failed before the
      # changed service spec became active. Recreate immediately on retry.
      ALLOY_STATE_ACTIVATION_REQUIRED=1
    fi
    normalize_alloy_state_volume "$volume_name"
    return 0
  fi
  if [[ "$marker_status" != "missing" ]]; then
    echo "ERROR: unexpected Alloy state marker probe result" >&2
    return 1
  fi

  if [[ -n "$alloy_container" ]]; then
    # Stop cleanly so positions.yml and the remote-write WAL are consistent,
    # then stage the disposable container-layer state on the host before
    # writing anything into the new named volume. This ordering prevents the
    # first persistent-state rollout from causing one final historical replay.
    if [[ "$state" == "running" ]]; then
      docker stop --time=30 "$alloy_container" >/dev/null
    fi

    staging="$(mktemp -d "${DEPLOY_DIR}/.alloy-state.XXXXXX")"
    if ! docker cp "${alloy_container}:/data-alloy/." "$staging/"; then
      rm -rf "$staging"
      echo "ERROR: failed to stage current Alloy state" >&2
      return 1
    fi
    if ! docker run --rm --network none --user 0:0 \
      "${MAINTENANCE_PROVENANCE_LABELS[@]}" \
      --label com.docker.compose.service=deploy-alloy-state \
      -v "${staging}:/source:ro" \
      -v "${volume_name}:/data-alloy" \
      --entrypoint sh "$ALLOY_IMAGE" \
      -c 'tar -C /source -cf - . | tar -C /data-alloy -xpf -'; then
      rm -rf "$staging"
      echo "ERROR: failed to seed persistent Alloy state" >&2
      return 1
    fi
    rm -rf "$staging"
    echo "Migrated Alloy state from ${alloy_container} into ${volume_name}" >&2
    ALLOY_STATE_ACTIVATION_REQUIRED=1
  else
    echo "No existing Alloy container; initializing an empty state volume" >&2
  fi

  docker run --rm --network none --user 0:0 \
    "${MAINTENANCE_PROVENANCE_LABELS[@]}" \
    --label com.docker.compose.service=deploy-alloy-state \
    -v "${volume_name}:/data-alloy" \
    --entrypoint sh "$ALLOY_IMAGE" \
    -c "touch '${marker}'"
  normalize_alloy_state_volume "$volume_name"
}

deploy_disk_free_kb() {
  df -Pk "$DEPLOY_DIR" | awk 'NR == 2 {print $4}'
}

ensure_deploy_disk_headroom() {
  local free_kb

  free_kb="$(deploy_disk_free_kb)"
  if (( free_kb < DEPLOY_PRUNE_FREE_KB )); then
    echo "Low deploy disk headroom (${free_kb} KiB available); pruning Docker builder cache" >&2
    # The crawler host should run pulled images, not depend on local build
    # cache.
    docker builder prune -af >/dev/null || true
    free_kb="$(deploy_disk_free_kb)"
  fi

  if (( free_kb < DEPLOY_MIN_FREE_KB )); then
    echo "Deploy disk still low (${free_kb} KiB available); pruning unused Docker images" >&2
    # This preflight runs before pull/quiesce, so the active crawler and
    # browser images are still protected by running containers. Remove every
    # other image; rollback can pull its immutable digest with the fresh GHCR
    # credentials if it is ever needed after release mutation begins.
    docker image prune -af >/dev/null || true
    free_kb="$(deploy_disk_free_kb)"
  fi

  if (( free_kb < DEPLOY_MIN_FREE_KB )); then
    echo "ERROR: insufficient deploy disk headroom (${free_kb} KiB available; need ${DEPLOY_MIN_FREE_KB} KiB)" >&2
    df -h "$DEPLOY_DIR" >&2 || true
    docker system df >&2 || true
    return 1
  fi

  echo "Deploy disk headroom OK: ${free_kb} KiB available" >&2
}

verify_compose_service_image() {
  local service="$1"
  local expected_ref="$2"
  local container_id actual_ref

  container_id="$(docker compose ps -aq "$service" 2>/dev/null || true)"
  if [[ -z "$container_id" ]]; then
    echo "ERROR: image identity check found no container for ${service}" >&2
    return 1
  fi
  actual_ref="$(docker inspect "$container_id" --format '{{.Config.Image}}')"
  if [[ "$actual_ref" != "$expected_ref" ]]; then
    echo "ERROR: ${service} image identity does not match the deployment manifest" >&2
    return 1
  fi
}

verify_deployed_image_identity() {
  local service

  verify_compose_service_image redis "$REDIS_IMAGE"
  local services=(worker-1 worker-2 worker-3 exporter drain lightpanda-claimant)
  if [[ "$CRAWLER_RUNTIME_BACKEND" == go ]]; then
    services=(ordinary-go lease-reaper exporter drain)
  fi
  for service in "${services[@]}"; do
    verify_compose_service_image "$service" "$CRAWLER_IMAGE_REF"
  done
  if [[ "$CRAWLER_RUNTIME_BACKEND" == legacy ]]; then
    verify_compose_service_image browser-1 "$BROWSER_IMAGE_REF"
  fi
  verify_compose_service_image alloy "$ALLOY_IMAGE"
}

running_compose_oneoff_containers() {
  docker ps \
    --filter "label=com.docker.compose.project=${COMPOSE_PROJECT_NAME}" \
    --filter "label=com.docker.compose.oneoff=True" \
    --format '{{.ID}}\t{{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Label "com.docker.compose.service"}}\t{{.Command}}'
}

ensure_no_running_compose_oneoffs() {
  local rows

  rows="$(running_compose_oneoff_containers)"
  if [[ -z "$rows" ]]; then
    echo "No running Docker Compose one-off containers detected for project ${COMPOSE_PROJECT_NAME}" >&2
    return 0
  fi

  cat >&2 <<EOF
ERROR: running Docker Compose one-off containers detected for project ${COMPOSE_PROJECT_NAME}.
Deploy is refusing to overlap a production one-off job because it may keep
running older crawler code while this deploy restarts services and reseeds
Redis-backed schedules.

Container ID\tName\tImage\tStatus\tCompose service\tCommand
${rows}

Wait for the one-off job to finish, or intentionally stop it after confirming
with the operator who started it, then rerun the deploy.
EOF
  return 1
}

running_typesense_maintenance_containers() {
  docker ps \
    --filter 'name=^/crawler-(backfill|refresh)-typesense-' \
    --format '{{.ID}}\t{{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Command}}'
}

ensure_no_running_typesense_maintenance() {
  local rows

  rows="$(running_typesense_maintenance_containers)"
  if [[ -z "$rows" ]]; then
    echo "No running Typesense maintenance containers detected" >&2
    return 0
  fi

  cat >&2 <<EOF
ERROR: running Typesense maintenance containers detected.
Deploy is refusing to overlap a full backfill or count refresh because its
inline crawler sync also refreshes Typesense and could publish partial counts.

Container ID\tName\tImage\tStatus\tCommand
${rows}

Wait for the maintenance job to finish, then rerun the deploy.
EOF
  return 1
}

# Fail before touching services if an operator one-off is still running.
# Example: `docker compose run --rm worker-1 go-typesense-exporter --sync-registry`
# receives the Compose label `com.docker.compose.oneoff=True` and otherwise
# survives the named-service stop/recreate sequence below.
ensure_no_running_compose_oneoffs
ensure_no_running_typesense_maintenance
ensure_reconciliation_wrapper_compatible
source "$INCOMING_DIR/scripts/native-deploy-tools.sh"
initialize_native_deploy_tools
run_native_postgresql_preflight
# Both schema setup and rollback's registry resync depend on search readiness.
if ! curl --fail --silent --proto '=http,https' --connect-timeout 3 --max-time 10 \
  --url "${TYPESENSE_PROTOCOL}://${TYPESENSE_HOST}:${TYPESENSE_PORT}/health" | \
  python3 -c 'import json, sys; sys.exit(0 if json.load(sys.stdin).get("ok") is True else 1)' 2>/dev/null; then
  echo "ERROR: Typesense is not ready for crawler deployment or rollback" >&2
  exit 1
fi
initialize_ghcr_docker_config

# Resolve and authenticate the exact pre-deploy release before any active
# pointer or deploy artifact can change. The presence-aware spec archive is
# the recovery authority for first rollouts where a newly introduced artifact
# (such as the bridge verifier) does not yet exist in the active directory.
verify_active_deploy_snapshot
ROLLBACK_ACTIVE_RELEASE_TARGET="$ACTIVE_RELEASE_DIR"
ROLLBACK_ACTIVE_IMAGE_OVERRIDE="$ACTIVE_IMAGE_OVERRIDE"
rm -f "$ROLLBACK_ENV_FILE" "$ROLLBACK_SPEC_ARCHIVE"
if ! snapshot_active_deploy_specs; then
  rm -f "$ROLLBACK_ENV_FILE" "$ROLLBACK_SPEC_ARCHIVE"
  exit 1
fi
ENV_FILE_WAS_PRESENT=1
if ! install -m 0600 "$ACTIVE_ENV_SNAPSHOT" "$ROLLBACK_ENV_FILE"; then
  rm -f "$ROLLBACK_ENV_FILE" "$ROLLBACK_SPEC_ARCHIVE"
  exit 1
fi
arm_deploy_rollback
activate_staged_deploy_specs
BRIDGE_VERIFIER="$ACTIVE_BRIDGE_VERIFIER"
export JOBSEEK_BRIDGE_VERIFIER="$ACTIVE_BRIDGE_VERIFIER"

# Resolve any interrupted data-only transaction only after rollback is armed.
# On the first v3 rollout, reapply the exact pre-push main CSV snapshot with
# the committed old runtime and atomically bind it as rollback evidence. A
# failed recovery or bootstrap returns through the armed spec/release restore.
bash "$INCOMING_DIR/scripts/crawler-csv-sync-host.sh" --recover-only
verify_active_deploy_snapshot
ROLLBACK_ACTIVE_RELEASE_TARGET="$ACTIVE_RELEASE_DIR"
ROLLBACK_ACTIVE_IMAGE_OVERRIDE="$ACTIVE_IMAGE_OVERRIDE"
bash "$INCOMING_DIR/scripts/crawler-csv-sync-host.sh" \
  --bootstrap-current \
  "$JOBSEEK_PREVIOUS_DATA_REVISION" \
  "$JOBSEEK_PREVIOUS_RUNTIME_CONTRACT_SHA256" \
  "$JOBSEEK_PREVIOUS_DATA_CONTRACT_SHA256" \
  "$JOBSEEK_PREVIOUS_DATA_CANDIDATE_ID" \
  "$JOBSEEK_PREVIOUS_DATA_ARCHIVE_SHA256"
verify_active_deploy_snapshot
ROLLBACK_ACTIVE_RELEASE_TARGET="$ACTIVE_RELEASE_DIR"
ROLLBACK_ACTIVE_IMAGE_OVERRIDE="$ACTIVE_IMAGE_OVERRIDE"

# Bind Compose to the only generation name the CI-authenticated transport can
# publish. The directory is not created until the pinned image revalidates the
# complete PKI below.
select_claimant_credential_generation

# ── Stop any manually-started containers that conflict with compose ──
# `indexnow` was retired in #2821 (companies left the index); the rm is
# kept here to clean up boxes that still have a manually-started one.
legacy_containers=(redis worker-1 worker-2 worker-3 browser-1 exporter drain lightpanda-claimant indexnow alloy)
docker stop --time=60 "${legacy_containers[@]}" 2>/dev/null || true
docker rm "${legacy_containers[@]}" 2>/dev/null || true

# ── Write env file ──────────────────────────────────────────────────
# Proxy vars are expanded with ``:-`` defaults so an intentionally disabled
# proxy doesn't break the deploy. PROXY_PROVIDER=none is the intentional
# direct-egress switch; a selected provider with no URL fails closed when a
# proxy-required client is created.

cat > "$ENV_FILE" <<EOF
OWNER=${OWNER}
CRAWLER_RUNTIME_BACKEND=${CRAWLER_RUNTIME_BACKEND}
COMPOSE_PROFILES=${CRAWLER_COMPOSE_PROFILES}
ORDINARY_GO_WORKER_MODE=${ORDINARY_GO_WORKER_MODE}
ORDINARY_GO_RENDERED_DETAILS=${ORDINARY_GO_RENDERED_DETAILS}
ORDINARY_GO_RESTART_POLICY=${ORDINARY_GO_RESTART_POLICY}
ORDINARY_OWNERSHIP_SOURCE_REVISION=
ORDINARY_OWNERSHIP_ROUTING_EPOCH=
ORDINARY_OWNERSHIP_PLAN_SHA256=
ORDINARY_OWNERSHIP_PROJECTION_SHA1=
CRAWLER_IMAGE_TAG=${IMAGE_TAG}
CRAWLER_IMAGE_REF=${CRAWLER_IMAGE_REF}
BROWSER_IMAGE_REF=${BROWSER_IMAGE_REF}
LIGHTPANDA_B0_CREDENTIAL_DIR=${LIGHTPANDA_B0_CREDENTIAL_DIR}
LIGHTPANDA_B0_SERVICE_HOST=10.0.0.5
LIGHTPANDA_B0_QUEUE_NAMESPACE=production-b0
LIGHTPANDA_B0_SHARD_ID=lightpanda-b0
JOBSEEK_DEPLOY_REVISION=${JOBSEEK_DEPLOY_REVISION}
JOBSEEK_RUNTIME_CONTRACT_SHA256=${JOBSEEK_RUNTIME_CONTRACT_SHA256}
LOCAL_DATABASE_URL=${LOCAL_DATABASE_URL}
R2_ACCESS_KEY_ID=${R2_ACCESS_KEY_ID}
R2_SECRET_ACCESS_KEY=${R2_SECRET_ACCESS_KEY}
R2_ENDPOINT_URL=${R2_ENDPOINT_URL}
R2_DOMAIN_URL=${R2_DOMAIN_URL}
R2_BUCKET=${R2_BUCKET}
GRAFANA_PROM_URL=${GRAFANA_PROM_URL}
GRAFANA_PROM_USERNAME=${GRAFANA_PROM_USERNAME}
GRAFANA_PROM_PASSWORD=${GRAFANA_PROM_PASSWORD}
GRAFANA_LOKI_URL=${GRAFANA_LOKI_URL}
GRAFANA_LOKI_USERNAME=${GRAFANA_LOKI_USERNAME}
GRAFANA_LOKI_PASSWORD=${GRAFANA_LOKI_PASSWORD}
TYPESENSE_HOST=${TYPESENSE_HOST}
TYPESENSE_PORT=${TYPESENSE_PORT}
TYPESENSE_PROTOCOL=${TYPESENSE_PROTOCOL}
TYPESENSE_OPERATIONS_KEY=${TYPESENSE_OPERATIONS_KEY}
PROXY_PROVIDER=${PROXY_PROVIDER:-none}
WEBSHARE_PROXY_URLS=${WEBSHARE_PROXY_URLS:-[]}
WEBSHARE_PROXY_URL=${WEBSHARE_PROXY_URL:-}
EOF

# Lock down the env file — it contains proxy + DB + R2 creds. Default
# umask on some images is 0022, which would leave this world-readable.
chmod 600 "$ENV_FILE"

# ── Pull images and preflight while the old stack is still serving ────
cd "$DEPLOY_DIR"
start_maintenance_window

# Activate persistent Alloy state before any later deploy step can fail and
# run the rollback against the new Compose service spec. On the first rollout
# this migrates the live cursor and immediately recreates Alloy on the volume;
# later deploys take the no-restart fast path here.
prepare_alloy_state_volume
if (( ALLOY_STATE_ACTIVATION_REQUIRED )); then
  docker compose up -d --force-recreate alloy
fi

ensure_deploy_disk_headroom

pull_deploy_images
actual_runtime_backend="$(crawler_image_runtime_backend "$CRAWLER_IMAGE_REF")"
[[ "$actual_runtime_backend" == "$CRAWLER_RUNTIME_BACKEND" ]] || {
  echo "ERROR: incoming process topology differs from its immutable image capability" >&2
  exit 1
}
prepare_claimant_credential_generation
finalize_claimant_credential_generation
prepare_forward_data_snapshot

docker compose up -d redis

# Retirement is Go-to-Go: fail before stopping writers if the selected rollback
# image cannot restore the native topology and maintenance contract.
previous_runtime_image="$(read_exact_release_value "$ROLLBACK_ACTIVE_RELEASE_TARGET/environment.env" CRAWLER_IMAGE_REF)"
[[ "$(crawler_image_runtime_backend "$previous_runtime_image")" == go && \
   "$(crawler_image_maintenance_backend "$previous_runtime_image")" == native ]] || {
  echo "ERROR: deployment requires a verified native Go rollback image" >&2
  exit 1
}
# This full-fleet inspection is read-only and is not a repair authority. Run it
# using the old Go image while its stack serves. This keeps inspection compatible
# with the pre-migration schema and credentials; apply reopens its own current SQL snapshot,
# checks ownership each page, and uses the same atomic per-schedule CAS.
inspect_default_missing_schedules

# ── Quiesce every local-Postgres writer before schema cutover ──────
# Migrations may introduce a database/runtime protocol (for example the
# shared-writer/oldest-writer-floor CDC boundary). Stop both sides before
# schema migration so no old process can write or advance a cursor in the interval
# between the schema change and the new containers starting. `--timeout 60`
# matches the app's 30s bounded drain with headroom before Docker sends
# SIGKILL. Redis and Alloy remain available throughout.
stop_crawler_services 30 lightpanda-claimant
stop_crawler_services 60 worker-1 worker-2 worker-3 browser-1 ordinary-go lease-reaper exporter drain

# ── Run native migrations on local Postgres ─────────────────────────
docker run --rm \
  --entrypoint /usr/local/bin/go-typesense-exporter \
  -e LOCAL_DATABASE_URL \
  -e CRAWLER_DB_ROLE=deploy-migrate \
  --network host \
  "${MAINTENANCE_PROVENANCE_LABELS[@]}" \
  --label com.docker.compose.service=deploy-migrate \
  "$CRAWLER_IMAGE_REF" \
  --migrate-local

# Revision 0022 changes durable Umantis identity before Redis is repaired.
# From this point, every rollback must restore the previous CSV config and run
# the current-image cutover repair (including parking incompatible old monitor
# schedules) before the old runtime may restart.
MIGRATION_CUTOVER_REACHED=1

# ── Patch Typesense schema (idempotent — adds fields / repairs indexes) ─
# Must run BEFORE `crawler sync`, otherwise the next sync would upsert docs
# containing fields that the live schema doesn't know about. Existing-field
# index alters are synchronous and may scan the full collection, so all writers
# stay quiesced until setup completes; Typesense continues serving reads.
docker run --rm \
  -e TYPESENSE_HOST \
  -e TYPESENSE_PORT \
  -e TYPESENSE_PROTOCOL \
  -e TYPESENSE_OPERATIONS_KEY \
  --network host \
  "${MAINTENANCE_PROVENANCE_LABELS[@]}" \
  --label com.docker.compose.service=deploy-setup-typesense \
  "$CRAWLER_IMAGE_REF" \
  go-typesense-exporter --setup-schemas

# Recover expired opaque attempts against the still-selected canonical config
# before registry lane cleanup. Live attempts retain their exact authority.
drain_expired_worker_leases deploy-pre-sync-reap

# ── Sync board config from CSV → local Postgres + Redis + Typesense ──
forward_sync_command=(go-typesense-exporter --sync-registry)
if [[ "$CRAWLER_RUNTIME_BACKEND" == go ]]; then
  forward_sync_command+=(--require-native)
fi
if [[ "$(crawler_image_registry_guard "$CRAWLER_IMAGE_REF")" == guarded ]]; then
  forward_sync_command+=(--refusal-dispatch "gh workflow run deploy-crawler-browser.yml -R ${OWNER}/jobseek --ref main")
  if [[ -n "$ALLOW_BOARD_DISABLES" ]]; then
    forward_sync_command+=(--allow-board-disables "$ALLOW_BOARD_DISABLES")
  fi
elif [[ -n "$ALLOW_BOARD_DISABLES" ]]; then
  echo "ERROR: the deployed crawler image predates the board-disable limit; allow_board_disables is unsupported" >&2
  exit 1
fi
FORWARD_SYNC_STARTED=1
docker run --rm \
  -e LOCAL_DATABASE_URL \
  -e CRAWLER_DB_ROLE=deploy-sync \
  -e CRAWLER_DB_POOL_MIN=0 \
  -e CRAWLER_DB_POOL_MAX=4 \
  -e TYPESENSE_HOST \
  -e TYPESENSE_PORT \
  -e TYPESENSE_PROTOCOL \
  -e TYPESENSE_OPERATIONS_KEY \
  --network host \
  -v "$FORWARD_DATA_SNAPSHOT:/app/data:ro" \
  "${MAINTENANCE_PROVENANCE_LABELS[@]}" \
  --label com.docker.compose.service=deploy-sync \
  "$CRAWLER_IMAGE_REF" \
  "${forward_sync_command[@]}"

# Revision 0021 is idempotent, but Alembic records it only once. If an earlier
# forward attempt reached the migration and then rolled back, the restored
# Teamtailor runtime could have re-admitted NW's legacy URLs. Reapply that exact
# bounded repair after the current WTTJ config is synced and before any worker
# can claim the board.
docker run --rm \
  -e LOCAL_DATABASE_URL \
  -e CRAWLER_DB_ROLE=deploy-nw-provider-cutover \
  -e CRAWLER_DB_POOL_MIN=0 \
  -e CRAWLER_DB_POOL_MAX=4 \
  --network host \
  "${MAINTENANCE_PROVENANCE_LABELS[@]}" \
  --label com.docker.compose.service=deploy-nw-provider-cutover \
  "$CRAWLER_IMAGE_REF" \
  go-typesense-exporter --repair-nw-provider-cutover

# Revision 0022 canonicalizes durable PostgreSQL identities. Existing Redis
# scrape hashes predate that transaction, so repair and verify them while all
# workers are still quiesced. The same current-image command also runs after a
# previous-config rollback and parks only the incompatible old Umantis monitor
# schedules before that runtime may restart.
repair_umantis_identity_cutover deploy-umantis-identity-cutover
repair_worker_route_cutover deploy-worker-route-cutover
prepare_default_go_epoch
repair_default_missing_schedules apply

# ── Start the crawler stack on the freshly seeded Redis state ────────
# Explicit service targets preserve the stopped legacy Murmur containers for
# audit/rollback. Never use --remove-orphans while those containers are parked.
docker compose up -d "${CRAWLER_STACK_SERVICES[@]}"

# Force-recreate alloy so it picks up any alloy.river bind-mount changes.
# Compose's plain ``up -d`` does not recreate a service when only the
# bind-mounted file's content changed — the service spec is unchanged
# from compose's perspective. Without this step, alloy keeps serving
# the previous config indefinitely (the container's bind-mount is
# pinned to the old inode rsync replaced). One extra ~2s alloy restart
# per deploy is well worth not having silent observability drift.
docker compose up -d --force-recreate alloy

# Gate success on the core crawler services actually running.
wait_for_core_services
reconciliation_wrapper_is_compatible
verify_deployed_image_identity
if [[ "$EXERCISE_COLD_ROLLBACK" == true ]]; then
  echo "Candidate is ready; exercising the complete prior-release cold rollback" >&2
  rollback_deploy 0
fi
stop_maintenance_window

# ── Cleanup ──────────────────────────────────────────────────────────
deploy_success_temporary="$(mktemp "${DEPLOY_DIR}/.crawler-deploy-success.XXXXXX")"
printf '%s\n' \
  "CRAWLER_IMAGE_TAG=$IMAGE_TAG" \
  "CRAWLER_IMAGE_REF=$CRAWLER_IMAGE_REF" \
  "BROWSER_IMAGE_REF=$BROWSER_IMAGE_REF" \
  "REDIS_IMAGE_REF=$REDIS_IMAGE" \
  "ALLOY_IMAGE_REF=$ALLOY_IMAGE" \
  "JOBSEEK_DEPLOY_REVISION=$JOBSEEK_DEPLOY_REVISION" \
  "JOBSEEK_RUNTIME_CONTRACT_SHA256=$JOBSEEK_RUNTIME_CONTRACT_SHA256" \
  >"$deploy_success_temporary"
chmod 0644 "$deploy_success_temporary"
publish_active_deploy_release \
  "$deploy_success_temporary" \
  "$FORWARD_DATA_SNAPSHOT" \
  "$FORWARD_DATA_FILES_MANIFEST"
# The active generation pointer is the one atomic commit for Compose, env, and
# success-marker state. Keep rollback armed through validation of that exact
# generation; a process crash before the pointer swap leaves the prior release
# selected, while a crash after it leaves the complete new release selected.
# Keep the active generation, the immediate rollback target, any durable
# publication-journal references, and a bounded recent rollback window. This
# runs while the global mutation lock is still held, so no candidate generation
# can be pruned while another publisher is preparing it.
bash "$INCOMING_DIR/scripts/crawler-csv-sync-host.sh" \
  --prune-only "$ROLLBACK_ACTIVE_RELEASE_TARGET" "" "$FORWARD_DATA_STAGING_ROOT"
disarm_deploy_rollback
cleanup_forward_data_snapshot
rm -f "$deploy_success_temporary" "$ROLLBACK_ENV_FILE" "$ROLLBACK_SPEC_ARCHIVE" || true
publish_legacy_success_marker || {
  echo "WARNING: could not refresh deprecated crawler success-marker path" >&2
}
# Preserve the recent digest-pinned releases retained for delayed rollback.
# The emergency preflight above may prune unused images only when disk is
# already below the minimum required to deploy safely.
docker image prune -f || true
echo "Deploy complete: $(docker compose ps --format '{{.Name}}' | tr '\n' ' ')"
