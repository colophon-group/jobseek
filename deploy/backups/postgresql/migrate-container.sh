#!/usr/bin/env bash
# Replace the current PostgreSQL 16 container with the pgBackRest-capable image.
set -euo pipefail

CURRENT_NAME="postgres"
ROLLBACK_NAME="postgres-rollback-pre-pgbackrest"
CURRENT_IMAGE="postgres:16-alpine"
TARGET_IMAGE="jobseek-postgres:16-pgbackrest"
DATA_DIR="/mnt/HC_Volume_105256309/pgdata"
CONFIG_DIR="/etc/jobseek-backup/postgresql"
SPOOL_DIR="/var/lib/jobseek-backup/postgresql/spool"
REPOSITORY_DIR="/mnt/jobseek-postgresql-backups"
NETWORK_CONFIG=/etc/jobseek-ingress/postgresql-network.env
POSTGRES_LISTEN_ADDRESSES='*'
POSTGRES_SHM_SIZE=1g
POSTGRES_SHM_BYTES=1073741824
POSTGRES_LOG_DRIVER=json-file
POSTGRES_LOG_MAX_SIZE=50m
POSTGRES_LOG_MAX_FILES=3
COLD_HOST_PATH=/var/lib/jobseek-postgresql/cold-tablespaces/jobseek_posting_archive
COLD_CONTAINER_PATH=/var/lib/postgresql/cold/jobseek_posting_archive
COLD_BIND=()

if [[ -f "$NETWORK_CONFIG" ]]; then
  # shellcheck disable=SC1090
  source "$NETWORK_CONFIG"
  POSTGRES_LISTEN_ADDRESSES="${JOBSEEK_POSTGRES_LISTEN_ADDRESSES:-}"
  [[ "$POSTGRES_LISTEN_ADDRESSES" =~ ^127\.0\.0\.1,(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.)[0-9.]+$ ]] || {
    echo "Invalid repo-owned PostgreSQL listener policy" >&2
    exit 1
  }
fi

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

cold_mount_spec() {
  docker inspect "$1" --format '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/cold/jobseek_posting_archive"}}{{.Type}}|{{.Source}}|{{.RW}}{{end}}{{end}}'
}

prepare_cold_mount() {
  local data="$1" container="$2" minimum_bytes="${3:-1}" mount root_device ownership blocks block_bytes inodes
  local link registered=0
  COLD_BIND=()
  [[ -d "$data/pg_tblspc" ]] || fail "PostgreSQL data directory cannot be attested"
  # Only the protected cold bind survives container replacement. Reject any
  # other registration before stopping or removing a container.
  for link in "$data"/pg_tblspc/*; do
    [[ -e "$link" || -L "$link" ]] || continue
    [[ -L "$link" && "$(readlink "$link")" == "$COLD_CONTAINER_PATH" && "$registered" == 0 ]] ||
      fail "unrecognized registered PostgreSQL tablespace path"
    registered=1
  done
  mount="$(cold_mount_spec "$container")" || return 1
  [[ -z "$mount" || "$mount" == "bind|$COLD_HOST_PATH|true" ]] ||
    fail "unexpected PostgreSQL cold mount on $container"
  if [[ -z "$mount" && ! -e "$COLD_HOST_PATH" && ! -L "$COLD_HOST_PATH" && "$registered" == 0 ]]; then
    return 0
  fi
  [[ -d "$COLD_HOST_PATH" && "$(readlink -f "$COLD_HOST_PATH")" == "$COLD_HOST_PATH" ]] ||
    fail "PostgreSQL cold mount source is missing or symlinked"
  root_device="$(stat -c %d /)"
  [[ "$(stat -c %d "$COLD_HOST_PATH")" == "$root_device" && "$(stat -c %d "$data")" != "$root_device" ]] ||
    fail "PostgreSQL cold mount must be on root and off the PGDATA device"
  ownership="$(stat -c '%u:%g:%a' "$COLD_HOST_PATH")"
  [[ "$ownership" == "$(stat -c '%u:%g' "$data"):700" ]] ||
    fail "PostgreSQL cold mount must match PGDATA ownership and have mode 0700"
  local parent owner mode
  for parent in "$(dirname "$COLD_HOST_PATH")" "$(dirname "$(dirname "$COLD_HOST_PATH")")"; do
    read -r owner mode < <(stat -c '%u %a' "$parent")
    [[ "$owner" == 0 && "$mode" =~ ^[0-7]{3,4}$ && $((8#$mode & 0022)) -eq 0 ]] ||
      fail "PostgreSQL cold mount parents must be root-controlled"
  done
  read -r blocks block_bytes inodes < <(stat -f -c '%a %S %d' "$COLD_HOST_PATH")
  [[ "$blocks" =~ ^[0-9]+$ && "$block_bytes" =~ ^[0-9]+$ && "$inodes" =~ ^[0-9]+$ ]] ||
    fail "cannot measure PostgreSQL cold mount free blocks and inodes"
  (( blocks * block_bytes >= minimum_bytes && inodes > 0 )) ||
    fail "PostgreSQL cold mount has insufficient free bytes or inodes"
  if [[ "$registered" == 1 ]]; then
    [[ -n "$mount" ]] || fail "refusing to start PostgreSQL without its registered cold tablespace mount"
    compgen -G "$COLD_HOST_PATH/PG_16_*" >/dev/null ||
      fail "registered PostgreSQL cold tablespace files are missing"
  fi
  COLD_BIND=(--mount "type=bind,src=$COLD_HOST_PATH,dst=$COLD_CONTAINER_PATH")
}

verify_cold_mount() {
  local container="$1"
  if [[ -n "${COLD_BIND[0]:-}" ]]; then
    [[ "$(cold_mount_spec "$container")" == "bind|$COLD_HOST_PATH|true" ]] ||
      fail "replacement PostgreSQL cold bind is absent"
    [[ "$(docker exec --user postgres "$container" stat -c '%d:%i' "$COLD_CONTAINER_PATH")" == "$(stat -c '%d:%i' "$COLD_HOST_PATH")" ]] ||
      fail "PostgreSQL cold bind is backed by a different directory"
    docker exec --user postgres "$container" test -w "$COLD_CONTAINER_PATH"
  fi
}

usage() {
  echo "Usage: $0 <apply|rollback|finalize>" >&2
}

wait_ready() {
  local attempts=0
  until docker exec "$CURRENT_NAME" pg_isready -U crawler -d crawler >/dev/null 2>&1; do
    attempts=$((attempts + 1))
    if [[ "$attempts" -ge 60 ]]; then
      return 1
    fi
    sleep 1
  done
}

rollback() {
  if docker container inspect "$ROLLBACK_NAME" >/dev/null 2>&1; then
    prepare_cold_mount "$DATA_DIR" "$ROLLBACK_NAME" || return 1
    docker rm -f "$CURRENT_NAME" >/dev/null 2>&1 || true
    docker rename "$ROLLBACK_NAME" "$CURRENT_NAME"
    docker start "$CURRENT_NAME" >/dev/null
    wait_ready
    echo "Restored the original PostgreSQL container"
  elif docker container inspect "$CURRENT_NAME" >/dev/null 2>&1; then
    prepare_cold_mount "$DATA_DIR" "$CURRENT_NAME" || return 1
    docker start "$CURRENT_NAME" >/dev/null
    wait_ready
    echo "Restarted the unchanged PostgreSQL container"
  else
    echo "Neither the current nor rollback PostgreSQL container exists" >&2
    return 1
  fi
}

apply() {
  test -s "$CONFIG_DIR/postgres.env"
  test -s "$CONFIG_DIR/pgbackrest.conf"
  test -x /usr/local/sbin/jobseek-postgresql-smoke-pgbackrest
  test -d "$DATA_DIR"
  test -d "$SPOOL_DIR"
  mountpoint -q "$REPOSITORY_DIR"
  [[ "$(findmnt -n -o FSTYPE "$REPOSITORY_DIR")" == cifs ]]
  docker image inspect "$TARGET_IMAGE" >/dev/null
  [[ "$(docker inspect "$CURRENT_NAME" --format '{{.Config.Image}}')" == "$CURRENT_IMAGE" ]]
  if docker container inspect "$ROLLBACK_NAME" >/dev/null 2>&1; then
    echo "Refusing to overwrite existing rollback container $ROLLBACK_NAME" >&2
    return 1
  fi

  prepare_cold_mount "$DATA_DIR" "$CURRENT_NAME" || return 1
  local current_mount current_version target_version
  current_mount="$(cold_mount_spec "$CURRENT_NAME")"
  if [[ -n "$current_mount" ]]; then
    verify_cold_mount "$CURRENT_NAME"
  fi
  current_version="$(docker exec "$CURRENT_NAME" postgres --version)"
  target_version="$(docker run --rm --entrypoint postgres "$TARGET_IMAGE" --version)"
  [[ "$target_version" == "$current_version" ]]

  # Exercise the exact mounted repository backup and restore path against an
  # isolated temporary cluster before accepting any production downtime.
  /usr/local/sbin/jobseek-postgresql-smoke-pgbackrest

  # Validate repository access and encryption before changing the live server.
  # Stanza creation itself happens in the replacement container, where
  # PostgreSQL's Unix socket is available.
  docker run --rm \
    --user 70:70 \
    --network host \
    --volume "$CONFIG_DIR:/etc/jobseek-backup:ro" \
    --volume "$CONFIG_DIR/pgbackrest.conf:/etc/pgbackrest/pgbackrest.conf:ro" \
    --volume "$SPOOL_DIR:/var/spool/pgbackrest" \
    --volume "$REPOSITORY_DIR:$REPOSITORY_DIR" \
    "$TARGET_IMAGE" \
    pgbackrest --stanza=jobseek repo-ls >/dev/null

  local rollback_needed=1
  # rc is assigned when the ERR trap executes.
  # shellcheck disable=SC2154
  trap 'rc=$?; if [[ "$rollback_needed" -eq 1 ]]; then rollback_needed=0; rollback || true; fi; exit "$rc"' ERR

  docker stop --time 60 "$CURRENT_NAME" >/dev/null
  docker rename "$CURRENT_NAME" "$ROLLBACK_NAME"
  rm -f "$SPOOL_DIR/archive-enabled"
  if [[ ! -e "$SPOOL_DIR/repository.lock" && ! -L "$SPOOL_DIR/repository.lock" ]]; then
    install -o "$(stat -c %u "$SPOOL_DIR")" -g "$(stat -c %g "$SPOOL_DIR")" \
      -m 0600 /dev/null "$SPOOL_DIR/repository.lock"
  fi
  [[ ! -L "$SPOOL_DIR/repository.lock" && -f "$SPOOL_DIR/repository.lock" ]]
  chmod 0600 "$SPOOL_DIR/repository.lock"
  chown "$(stat -c %u "$SPOOL_DIR"):$(stat -c %g "$SPOOL_DIR")" \
    "$SPOOL_DIR/repository.lock"

  docker run --detach \
    --name "$CURRENT_NAME" \
    --network host \
    --memory 4g \
    --shm-size "$POSTGRES_SHM_SIZE" \
    --log-driver "$POSTGRES_LOG_DRIVER" \
    --log-opt "max-size=$POSTGRES_LOG_MAX_SIZE" \
    --log-opt "max-file=$POSTGRES_LOG_MAX_FILES" \
    --restart unless-stopped \
    --env-file "$CONFIG_DIR/postgres.env" \
    --volume "$DATA_DIR:/var/lib/postgresql/data" \
    --volume "$CONFIG_DIR:/etc/jobseek-backup:ro" \
    --volume "$CONFIG_DIR/pgbackrest.conf:/etc/pgbackrest/pgbackrest.conf:ro" \
    --volume "$SPOOL_DIR:/var/spool/pgbackrest" \
    --volume "$REPOSITORY_DIR:$REPOSITORY_DIR" \
    ${COLD_BIND[@]+"${COLD_BIND[@]}"} \
    "$TARGET_IMAGE" \
    postgres \
      -c "listen_addresses=${POSTGRES_LISTEN_ADDRESSES}" \
      -c 'max_connections=100' \
      -c 'superuser_reserved_connections=3' \
      -c 'shared_buffers=1GB' \
      -c 'work_mem=16MB' \
      -c 'wal_level=replica' \
      -c 'max_wal_senders=3' \
      -c 'max_wal_size=4GB' \
      -c 'min_wal_size=1GB' \
      -c 'checkpoint_timeout=15min' \
      -c 'checkpoint_completion_target=0.9' \
      -c 'wal_compression=on' \
      -c 'archive_mode=on' \
      -c 'archive_command=test -f /var/spool/pgbackrest/archive-enabled && flock -s /var/spool/pgbackrest/repository.lock pgbackrest --stanza=jobseek archive-push %p' \
      -c 'archive_timeout=60s' >/dev/null

  wait_ready
  verify_cold_mount "$CURRENT_NAME"
  [[ "$(docker inspect "$CURRENT_NAME" --format '{{.HostConfig.ShmSize}}')" == "$POSTGRES_SHM_BYTES" ]]
  [[ "$(docker inspect "$CURRENT_NAME" --format '{{.HostConfig.LogConfig.Type}}')" == "$POSTGRES_LOG_DRIVER" ]]
  [[ "$(docker inspect "$CURRENT_NAME" --format '{{index .HostConfig.LogConfig.Config "max-size"}}')" == "$POSTGRES_LOG_MAX_SIZE" ]]
  [[ "$(docker inspect "$CURRENT_NAME" --format '{{index .HostConfig.LogConfig.Config "max-file"}}')" == "$POSTGRES_LOG_MAX_FILES" ]]
  [[ "$(
    docker exec "$CURRENT_NAME" df -B1 /dev/shm |
      awk 'NR == 2 { print $2 }'
  )" == "$POSTGRES_SHM_BYTES" ]]
  docker exec --user postgres "$CURRENT_NAME" pgbackrest --stanza=jobseek stanza-create
  docker exec --user postgres "$CURRENT_NAME" touch /var/spool/pgbackrest/archive-enabled
  docker exec --user postgres "$CURRENT_NAME" pgbackrest --stanza=jobseek check
  docker exec "$CURRENT_NAME" psql -U crawler -d crawler -v ON_ERROR_STOP=1 -Atc \
    "select current_setting('server_version'), current_setting('archive_mode'), current_setting('wal_level'), current_setting('max_wal_senders'), current_setting('max_wal_size'), current_setting('shared_buffers'), current_setting('max_connections'), current_setting('superuser_reserved_connections')"

  rollback_needed=0
  trap - ERR
  echo "PostgreSQL migration succeeded; retain $ROLLBACK_NAME until restore validation passes"
}

case "${1:-}" in
  apply)
    apply
    ;;
  rollback)
    rollback
    ;;
  finalize)
    prepare_cold_mount "$DATA_DIR" "$CURRENT_NAME"
    verify_cold_mount "$CURRENT_NAME"
    [[ "$(docker inspect "$CURRENT_NAME" --format '{{.Config.Image}}')" == "$TARGET_IMAGE" ]]
    [[ "$(docker inspect "$CURRENT_NAME" --format '{{.HostConfig.ShmSize}}')" == "$POSTGRES_SHM_BYTES" ]]
    [[ "$(docker inspect "$CURRENT_NAME" --format '{{.HostConfig.LogConfig.Type}}')" == "$POSTGRES_LOG_DRIVER" ]]
    [[ "$(docker inspect "$CURRENT_NAME" --format '{{index .HostConfig.LogConfig.Config "max-size"}}')" == "$POSTGRES_LOG_MAX_SIZE" ]]
    [[ "$(docker inspect "$CURRENT_NAME" --format '{{index .HostConfig.LogConfig.Config "max-file"}}')" == "$POSTGRES_LOG_MAX_FILES" ]]
    [[ "$(docker inspect "$ROLLBACK_NAME" --format '{{.State.Running}}')" == "false" ]]
    docker rm "$ROLLBACK_NAME" >/dev/null
    echo "Removed validated PostgreSQL rollback container"
    ;;
  *)
    usage
    exit 2
    ;;
esac
