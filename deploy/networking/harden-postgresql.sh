#!/usr/bin/env bash
# Replace PostgreSQL with a private-bind/HBA-constrained equivalent and retain rollback.
set -euo pipefail

ACTION="${1:-}"
CRAWLER_PRIVATE_IP="${JOBSEEK_CRAWLER_PRIVATE_IP:-}"
POSTGRES_PRIVATE_IP="${JOBSEEK_POSTGRES_PRIVATE_IP:-}"
CURRENT_NAME=postgres
ROLLBACK_NAME=postgres-rollback-pre-ingress
TARGET_IMAGE=jobseek-postgres:16-pgbackrest
CONFIG_DIR=/etc/jobseek-backup/postgresql
SPOOL_DIR=/var/lib/jobseek-backup/postgresql/spool
REPOSITORY_DIR=/mnt/jobseek-postgresql-backups
STATE_ROOT=/var/lib/jobseek-ingress/postgresql
ROLLBACK_ROOT="${STATE_ROOT}/rollback"
PENDING_FILE="${STATE_ROOT}/pending"
NETWORK_CONFIG=/etc/jobseek-ingress/postgresql-network.env
INSTALLED=/usr/local/sbin/jobseek-postgresql-network
ROLLBACK_UNIT=jobseek-postgresql-network-rollback
ROLLBACK_ARMED=0
POSTGRES_SHM_SIZE=1g
POSTGRES_SHM_BYTES=1073741824
POSTGRES_LOG_DRIVER=json-file
POSTGRES_LOG_MAX_SIZE=50m
POSTGRES_LOG_MAX_FILES=3
COLD_HOST_PATH=/var/lib/jobseek-postgresql/cold-tablespaces/jobseek_posting_archive
COLD_CONTAINER_PATH=/var/lib/postgresql/cold/jobseek_posting_archive
COLD_BIND=()

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

[[ "$ACTION" =~ ^(stage|commit|rollback|mount-cold)$ ]] || {
  echo "Usage: $0 <stage|commit|rollback|mount-cold MIN_AVAILABLE_BYTES>" >&2
  exit 2
}
[[ "$(id -u)" -eq 0 ]] || fail "must run as root"
if [[ "$ACTION" == mount-cold ]]; then
  [[ $# -eq 2 && "$2" =~ ^[1-9][0-9]{0,14}$ ]] || fail "mount-cold requires minimum available bytes"
else
  [[ $# -eq 1 ]] || fail "unexpected PostgreSQL network arguments"
fi
for value in "$CRAWLER_PRIVATE_IP" "$POSTGRES_PRIVATE_IP"; do
  [[ "$value" =~ ^10\.|^192\.168\.|^172\.(1[6-9]|2[0-9]|3[01])\. ]] ||
    fail "private IPv4 values are required"
  [[ "$value" != *$'\n'* && "$value" != *$'\r'* ]] || fail "invalid private IPv4 value"
done

install_layout() {
  install -d -o root -g root -m 0700 "$STATE_ROOT" "$ROLLBACK_ROOT"
  if [[ "$(readlink -f "${BASH_SOURCE[0]}")" != "$INSTALLED" ]]; then
    install -o root -g root -m 0755 "${BASH_SOURCE[0]}" "$INSTALLED"
  fi
}

cancel_rollback_timer() {
  # Never stop the service here: automatic rollback executes inside that
  # service, and stopping itself would terminate the restore mid-transaction.
  systemctl stop "${ROLLBACK_UNIT}.timer" >/dev/null 2>&1 || true
  systemctl reset-failed "${ROLLBACK_UNIT}.service" >/dev/null 2>&1 || true
}

wait_ready() {
  local attempts=0
  until docker exec "$CURRENT_NAME" pg_isready -U crawler -d crawler >/dev/null 2>&1; do
    attempts=$((attempts + 1))
    [[ "$attempts" -lt 60 ]] || return 1
    sleep 1
  done
}

data_dir() {
  docker inspect "$CURRENT_NAME" --format \
    '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Source}}{{end}}{{end}}'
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

lock_cold_lifecycle() {
  local lock
  for lock in /run/jobseek-backup-deployment.lock /run/jobseek-data-backup-postgresql.lock; do
    [[ ! -L "$lock" ]] || fail "unsafe PostgreSQL maintenance lock"
  done
  umask 077
  exec 8>/run/jobseek-backup-deployment.lock
  flock -w 60 8 || fail "backup deployment or PostgreSQL maintenance is active"
  exec 9>/run/jobseek-data-backup-postgresql.lock
  flock -w 60 9 || fail "PostgreSQL backup is active"
}

validate_backup() {
  mountpoint -q "$REPOSITORY_DIR" || fail "PostgreSQL backup repository is not mounted"
  python3 - <<'PY'
import json
import time
from pathlib import Path

status = json.loads(Path("/var/lib/jobseek-backup/status/postgresql.json").read_text())
fresh = time.time() - float(status.get("last_success_unix") or 0) <= 48 * 3600
if status.get("success") is not True or not fresh:
    raise SystemExit("a fresh successful PostgreSQL backup is required")
PY
}

validate_container_contract() {
  [[ "$(docker inspect "$CURRENT_NAME" --format '{{.Config.Image}}')" == "$TARGET_IMAGE" ]] ||
    fail "unexpected PostgreSQL image"
  [[ "$(docker inspect "$CURRENT_NAME" --format '{{.HostConfig.NetworkMode}}')" == host ]] ||
    fail "PostgreSQL must use host networking"
  [[ "$(docker inspect "$CURRENT_NAME" --format '{{.HostConfig.Memory}}')" == 4294967296 ]] ||
    fail "unexpected PostgreSQL memory limit"
  [[ "$(docker inspect "$CURRENT_NAME" --format '{{.HostConfig.ShmSize}}')" =~ ^[0-9]+$ ]] ||
    fail "unreadable PostgreSQL shared-memory limit"
  test -s "$CONFIG_DIR/postgres.env"
  test -s "$CONFIG_DIR/pgbackrest.conf"
  test -d "$SPOOL_DIR"
  test -d "$(data_dir)"
}

snapshot_hba() {
  local directory="$1" source owner mode
  source="$(data_dir)/pg_hba.conf"
  test -s "$source"
  cp -a "$source" "$directory/pg_hba.conf"
  owner="$(stat -c '%u:%g' "$source")"
  mode="$(stat -c '%a' "$source")"
  printf '%s\n' "$owner" >"$directory/hba-owner"
  printf '%s\n' "$mode" >"$directory/hba-mode"
  if [[ -f "$NETWORK_CONFIG" ]]; then
    cp -a "$NETWORK_CONFIG" "$directory/postgresql-network.env"
  else
    touch "$directory/network-config-absent"
  fi
}

snapshot_rejects_feed_local_login() {
  local hba="$1" first_rule
  # The staged policy writes this as the first active HBA rule. PostgreSQL
  # uses first-match ordering, so a later reject cannot protect old trust.
  first_rule="$(awk '/^[[:space:]]*(#|$)/ { next } { if (NF == 4) print $1, $2, $3, $4; exit }' "$hba")"
  [[ "$first_rule" == 'local all justup_feed_readonly reject' ]]
}

snapshot_feed_role_boundary() {
  local tx="$1" feed_role_present
  feed_role_present="$(docker exec "$CURRENT_NAME" psql -U crawler -d crawler -v ON_ERROR_STOP=1 -XAtc \
    "SELECT 1 FROM pg_roles WHERE rolname = 'justup_feed_readonly'")" ||
    fail "feed-role state cannot be verified before staging"
  [[ "$feed_role_present" == 1 || -z "$feed_role_present" ]] ||
    fail "feed-role state is invalid before staging"
  if [[ "$feed_role_present" == 1 ]]; then
    snapshot_rejects_feed_local_login "$tx/pg_hba.conf" ||
      fail "previous HBA would reopen feed-role local socket access"
    install -o root -g root -m 0600 /dev/null "$tx/feed-role-present"
  fi
}

write_network_config() {
  install -d -o root -g root -m 0700 /etc/jobseek-ingress
  local temporary
  temporary="$(mktemp /etc/jobseek-ingress/.postgresql-network.env.XXXXXX)"
  printf 'JOBSEEK_POSTGRES_LISTEN_ADDRESSES=127.0.0.1,%s\n' "$POSTGRES_PRIVATE_IP" >"$temporary"
  chown root:root "$temporary"
  chmod 0600 "$temporary"
  mv "$temporary" "$NETWORK_CONFIG"
}

write_hba() {
  local source owner mode uid gid temporary
  source="$(data_dir)/pg_hba.conf"
  owner="$(stat -c '%u:%g' "$source")"
  mode="$(stat -c '%a' "$source")"
  uid="${owner%%:*}"
  gid="${owner##*:}"
  temporary="$(mktemp "$(dirname "$source")/.pg_hba.conf.XXXXXX")"
  cat >"$temporary" <<EOF
# Managed by colophon-group/jobseek deploy/networking/harden-postgresql.sh.
# The Hetzner private path is isolated and source-restricted. TLS is not
# required by the current policy; SCRAM remains mandatory for every TCP path.
local all justup_feed_readonly reject
local all all trust
host crawler crawler 127.0.0.1/32 scram-sha-256
host crawler jobseek_labeller_readonly 127.0.0.1/32 scram-sha-256
host crawler crawler ::1/128 scram-sha-256
host crawler jobseek_labeller_readonly ::1/128 scram-sha-256
host crawler crawler ${CRAWLER_PRIVATE_IP}/32 scram-sha-256
host crawler jobseek_labeller_readonly ${CRAWLER_PRIVATE_IP}/32 scram-sha-256
# The Justup feed reader can connect only from the crawler host. It has no
# loopback or other host path and receives table grants separately.
host crawler justup_feed_readonly ${CRAWLER_PRIVATE_IP}/32 scram-sha-256
EOF
  chown "$uid:$gid" "$temporary"
  chmod "$mode" "$temporary"
  mv "$temporary" "$source"
}

restore_hba() {
  local tx="$1" target owner mode uid gid
  target="$(data_dir)/pg_hba.conf"
  owner="$(cat "$tx/hba-owner")"
  mode="$(cat "$tx/hba-mode")"
  uid="${owner%%:*}"
  gid="${owner##*:}"
  install -o "$uid" -g "$gid" -m "$mode" "$tx/pg_hba.conf" "$target"
  if [[ -f "$tx/postgresql-network.env" ]]; then
    install -o root -g root -m 0600 "$tx/postgresql-network.env" "$NETWORK_CONFIG"
  else
    rm -f "$NETWORK_CONFIG"
  fi
}

arm_rollback_timer() {
  cancel_rollback_timer
  systemd-run \
    --unit="$ROLLBACK_UNIT" \
    --on-active=15m \
    --property=Type=oneshot \
    --setenv="JOBSEEK_CRAWLER_PRIVATE_IP=${CRAWLER_PRIVATE_IP}" \
    --setenv="JOBSEEK_POSTGRES_PRIVATE_IP=${POSTGRES_PRIVATE_IP}" \
    "$INSTALLED" rollback >/dev/null
}

rollback() {
  local tx
  [[ -s "$PENDING_FILE" ]] || fail "no pending PostgreSQL network transaction"
  tx="$(cat "$PENDING_FILE")"
  [[ "$tx" == "$ROLLBACK_ROOT"/* && -s "$tx/pg_hba.conf" ]] || fail "invalid rollback state"
  if [[ -f "$tx/feed-role-present" ]]; then
    snapshot_rejects_feed_local_login "$tx/pg_hba.conf" ||
      fail "rollback would reopen feed-role local socket access"
  fi
  local candidate="$CURRENT_NAME" rollback_data
  if docker container inspect "$ROLLBACK_NAME" >/dev/null 2>&1; then
    candidate="$ROLLBACK_NAME"
  fi
  rollback_data="$(docker inspect "$candidate" --format \
    '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Source}}{{end}}{{end}}')" || return 1
  prepare_cold_mount "$rollback_data" "$candidate" || return 1
  cancel_rollback_timer
  if [[ "$candidate" == "$ROLLBACK_NAME" ]]; then
    docker rm -f "$CURRENT_NAME" >/dev/null 2>&1 || true
    # The rollback container keeps the original listener command and mounts.
    docker rename "$ROLLBACK_NAME" "$CURRENT_NAME"
    if [[ ! -e "$tx/mount-only" ]]; then restore_hba "$tx"; fi
    docker start "$CURRENT_NAME" >/dev/null
    wait_ready
  else
    if [[ ! -e "$tx/mount-only" ]]; then restore_hba "$tx"; fi
    if [[ "$(docker inspect "$CURRENT_NAME" --format '{{.State.Running}}')" != true ]]; then
      docker start "$CURRENT_NAME" >/dev/null
      wait_ready
    elif [[ ! -e "$tx/mount-only" ]]; then
      docker exec "$CURRENT_NAME" psql -U crawler -d crawler -Atc 'select pg_reload_conf()' >/dev/null
    fi
  fi
  rm -f "$PENDING_FILE"
  echo "Restored the previous PostgreSQL network policy"
}

rollback_on_error() {
  local status=$?
  trap - ERR EXIT
  if [[ "$ROLLBACK_ARMED" == 1 ]]; then
    rollback || true
  fi
  exit "$status"
}

run_replacement() {
  local data="$1"
  shift
  [[ -d "$data" ]] || fail "PostgreSQL data mount disappeared"
  if [[ ! -e "$SPOOL_DIR/repository.lock" && ! -L "$SPOOL_DIR/repository.lock" ]]; then
    install -o "$(stat -c %u "$SPOOL_DIR")" -g "$(stat -c %g "$SPOOL_DIR")" \
      -m 0600 /dev/null "$SPOOL_DIR/repository.lock"
  fi
  [[ ! -L "$SPOOL_DIR/repository.lock" && -f "$SPOOL_DIR/repository.lock" ]] ||
    fail "unsafe pgBackRest repository lock"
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
    --volume "$data:/var/lib/postgresql/data" \
    --volume "$CONFIG_DIR:/etc/jobseek-backup:ro" \
    --volume "$CONFIG_DIR/pgbackrest.conf:/etc/pgbackrest/pgbackrest.conf:ro" \
    --volume "$SPOOL_DIR:/var/spool/pgbackrest" \
    --volume "$REPOSITORY_DIR:$REPOSITORY_DIR" \
    ${COLD_BIND[@]+"${COLD_BIND[@]}"} \
    "$TARGET_IMAGE" "$@" >/dev/null
}

verify_local() {
  local settings shm_capacity
  wait_ready
  verify_cold_mount "$CURRENT_NAME"
  [[ "$(docker inspect "$CURRENT_NAME" --format '{{.HostConfig.ShmSize}}')" == "$POSTGRES_SHM_BYTES" ]] ||
    fail "unexpected PostgreSQL shared-memory limit"
  [[ "$(docker inspect "$CURRENT_NAME" --format '{{.HostConfig.LogConfig.Type}}')" == "$POSTGRES_LOG_DRIVER" ]] ||
    fail "unexpected PostgreSQL log driver"
  [[ "$(docker inspect "$CURRENT_NAME" --format '{{index .HostConfig.LogConfig.Config "max-size"}}')" == "$POSTGRES_LOG_MAX_SIZE" ]] ||
    fail "PostgreSQL log max-size is not bounded"
  [[ "$(docker inspect "$CURRENT_NAME" --format '{{index .HostConfig.LogConfig.Config "max-file"}}')" == "$POSTGRES_LOG_MAX_FILES" ]] ||
    fail "PostgreSQL log max-file is not bounded"
  shm_capacity="$(
    docker exec "$CURRENT_NAME" df -B1 /dev/shm |
      awk 'NR == 2 { print $2 }'
  )"
  [[ "$shm_capacity" == "$POSTGRES_SHM_BYTES" ]] ||
    fail "unexpected PostgreSQL /dev/shm capacity"
  settings="$(
    docker exec "$CURRENT_NAME" psql -U crawler -d crawler -v ON_ERROR_STOP=1 -Atc \
      "select current_setting('listen_addresses'), current_setting('password_encryption'), current_setting('archive_mode'), current_setting('max_connections'), current_setting('superuser_reserved_connections')"
  )"
  grep -Fqx "127.0.0.1,${POSTGRES_PRIVATE_IP}|scram-sha-256|on|100|3" <<<"$settings"
  docker exec --user postgres "$CURRENT_NAME" pgbackrest --stanza=jobseek check >/dev/null
}

stage() {
  local mode="${1:-network}" minimum_bytes="${2:-1}" running_image=""
  local -a postgres_args=(
    postgres
    -c "listen_addresses=127.0.0.1,${POSTGRES_PRIVATE_IP}"
    -c 'password_encryption=scram-sha-256'
    -c 'max_connections=100'
    -c 'superuser_reserved_connections=3'
    -c 'shared_buffers=1GB'
    -c 'work_mem=16MB'
    -c 'wal_level=replica'
    -c 'max_wal_senders=3'
    -c 'max_wal_size=4GB'
    -c 'min_wal_size=1GB'
    -c 'checkpoint_timeout=15min'
    -c 'checkpoint_completion_target=0.9'
    -c 'wal_compression=on'
    -c 'archive_mode=on'
    -c 'archive_command=test -f /var/spool/pgbackrest/archive-enabled && flock -s /var/spool/pgbackrest/repository.lock pgbackrest --stanza=jobseek archive-push %p'
    -c 'archive_timeout=60s'
  )
  [[ ! -e "$PENDING_FILE" ]] || fail "a PostgreSQL network transaction is already pending"
  ! docker container inspect "$ROLLBACK_NAME" >/dev/null 2>&1 || fail "rollback container already exists"
  validate_backup
  validate_container_contract
  local stamp tx data
  data="$(data_dir)"
  prepare_cold_mount "$data" "$CURRENT_NAME" "$minimum_bytes" || return 1
  local current_cold_mount
  current_cold_mount="$(cold_mount_spec "$CURRENT_NAME")"
  if [[ -n "$current_cold_mount" ]]; then
    verify_cold_mount "$CURRENT_NAME"
  fi
  if [[ "$mode" == mount-cold ]]; then
    [[ -n "${COLD_BIND[0]:-}" ]] || fail "prepare the dedicated PostgreSQL cold mount directory first"
    if [[ -n "$current_cold_mount" ]]; then
      verify_local
      echo "PostgreSQL cold mount is already active"
      return 0
    fi
    local first_cold_entry
    first_cold_entry="$(find "$COLD_HOST_PATH" -mindepth 1 -maxdepth 1 -print -quit)"
    [[ -z "$first_cold_entry" ]] || fail "new PostgreSQL cold mount source must be empty"
    running_image="$(docker inspect "$CURRENT_NAME" --format '{{.Image}}')"
    [[ "$running_image" =~ ^sha256:[a-f0-9]{64}$ ]] || fail "invalid running PostgreSQL image ID"
    [[ "$(docker image inspect "$TARGET_IMAGE" --format '{{.Id}}')" == "$running_image" ]] ||
      fail "mount-cold requires the current PostgreSQL image to remain selected"
    local configured_command argument
    configured_command="$(docker inspect "$CURRENT_NAME" --format '{{range .Config.Cmd}}{{println .}}{{end}}')"
    postgres_args=()
    while IFS= read -r argument; do
      postgres_args+=("$argument")
    done <<<"$configured_command"
    [[ "${postgres_args[0]}" == postgres ]] || fail "unexpected running PostgreSQL command"
  fi
  stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  tx="${ROLLBACK_ROOT}/${stamp}"
  install -d -o root -g root -m 0700 "$tx"
  snapshot_hba "$tx"
  snapshot_feed_role_boundary "$tx"
  if [[ "$mode" == mount-cold ]]; then touch "$tx/mount-only"; fi
  printf '%s\n' "$tx" >"${PENDING_FILE}.tmp"
  chmod 0600 "${PENDING_FILE}.tmp"
  mv "${PENDING_FILE}.tmp" "$PENDING_FILE"
  ROLLBACK_ARMED=1
  trap rollback_on_error ERR EXIT
  arm_rollback_timer
  if [[ "$mode" == network ]]; then
    write_network_config
    write_hba
  fi
  docker stop --time 60 "$CURRENT_NAME" >/dev/null
  docker rename "$CURRENT_NAME" "$ROLLBACK_NAME"
  run_replacement "$data" "${postgres_args[@]}"
  if [[ "$mode" == mount-cold ]]; then
    [[ "$(docker inspect "$CURRENT_NAME" --format '{{.Image}}')" == "$running_image" ]] ||
      fail "mount-cold PostgreSQL replacement selected a different image"
  fi
  verify_local
  ROLLBACK_ARMED=0
  trap - ERR EXIT
  if [[ "$mode" == mount-cold ]]; then
    commit mount-cold
  else
    echo "Staged private-only PostgreSQL listener; rollback container and timer retained"
  fi
}

commit() {
  verify_local
  [[ -s "$PENDING_FILE" ]] || fail "no pending PostgreSQL network transaction"
  [[ "$(docker inspect "$ROLLBACK_NAME" --format '{{.State.Running}}')" == false ]]
  cancel_rollback_timer
  docker rm "$ROLLBACK_NAME" >/dev/null
  rm -f "$PENDING_FILE"
  find "$ROLLBACK_ROOT" -mindepth 1 -maxdepth 1 -type d -mtime +14 -exec rm -rf -- {} +
  if [[ "${1:-}" == mount-cold ]]; then
    echo "Committed PostgreSQL container configuration"
  else
    echo "Committed private-only PostgreSQL listener"
  fi
}

if [[ "$ACTION" == mount-cold || -e "$COLD_HOST_PATH" || -L "$COLD_HOST_PATH" ]]; then
  lock_cold_lifecycle
fi
install_layout
case "$ACTION" in
  stage) stage ;;
  commit)
    prepare_cold_mount "$(data_dir)" "$CURRENT_NAME"
    commit
    ;;
  rollback) rollback ;;
  mount-cold) stage mount-cold "$2" ;;
esac
