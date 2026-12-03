#!/usr/bin/env bash
# Restore the latest production backup, or one supplied backup label, into a
# disposable, network-isolated PostgreSQL container and check every relation.
set -euo pipefail

# Compress the isolated restore on the existing root filesystem. The protected
# feed verifier exposes this profile by flag and keeps the restore receipt path.
if [[ "${1:-}" == --compressed-scratch ]]; then
  shift
  exec python3 - "${BASH_SOURCE[0]}" "$@" <<'COMPRESSED_RESTORE'
from contextlib import suppress
from pathlib import Path
import fcntl
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

GIB = 2**30
ROOT = Path("/var/lib/jobseek-backup/postgresql")
HOST_FLOOR = 12 * GIB
MEMORY_FLOOR = 900 * 2**20
RESTORE_TIMEOUT_SECONDS = 4 * 60 * 60
RESTORE_TERM_GRACE_SECONDS = 30
RESTORE_OWNER_LABEL = "org.jobseek.postgresql.restore-run"


def run(*arguments, check=True, timeout=30):
    result = subprocess.run(
        arguments, check=check, capture_output=True, text=True, timeout=timeout,
    )
    return result.stdout.strip()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def root_free():
    return shutil.disk_usage(ROOT).free


def memory_free():
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    raise RuntimeError("Available memory could not be measured")


def interrupt(_number, _frame):
    raise InterruptedError("Compressed restore was interrupted")


def stop(child):
    if child.poll() is not None:
        return
    # The leader is the nested Bash and its foreground Docker CLI shares this
    # process group. Signalling only the Bash can leave its traps deferred.
    with suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGTERM)
    try:
        child.wait(timeout=RESTORE_TERM_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait(timeout=15)


def owned_containers(run_id):
    listing = run(
        "/usr/bin/docker", "container", "ls", "--all", "--no-trunc",
        "--filter", f"label={RESTORE_OWNER_LABEL}={run_id}",
        "--format", "{{.ID}} {{.Names}}", timeout=10,
    )
    expected_names = {
        f"jobseek-postgresql-restore-{run_id}", f"jobseek-postgresql-restore-load-{run_id}"
    }
    result = []
    for line in listing.splitlines():
        fields = line.split()
        require(
            len(fields) == 2 and re.fullmatch(r"[a-f0-9]{64}", fields[0])
            and fields[1] in expected_names,
            "Cannot attest an isolated restore container",
        )
        result.append(fields[0])
    return result


def remove_owned_containers(run_id):
    # A Docker CLI exit does not establish that its daemon removed the
    # container. Verify the exact run's resources before touching the loop.
    for _ in range(3):
        containers = owned_containers(run_id)
        if not containers:
            return
        with suppress(subprocess.TimeoutExpired):
            run("/usr/bin/docker", "container", "rm", "--force", *containers, check=False, timeout=10)
        time.sleep(1)
    require(not owned_containers(run_id), "Isolated restore containers remain; retaining compressed scratch")



def wait_for_restore(child):
    started = time.monotonic()
    memory_pressure_at = None
    while child.poll() is None:
        now = time.monotonic()
        require(root_free() >= HOST_FLOOR, "Compressed restore reached the physical root reserve")
        require(now - started < RESTORE_TIMEOUT_SECONDS, "Compressed restore reached its time bound")
        if memory_free() >= MEMORY_FLOOR:
            memory_pressure_at = None
        elif memory_pressure_at is None:
            memory_pressure_at = now
        else:
            require(now - memory_pressure_at < 10, "Compressed restore reached the host memory reserve")
        time.sleep(1)
    require(child.returncode == 0, "The isolated PostgreSQL restore failed")
    require(root_free() >= HOST_FLOOR, "Compressed restore reached the physical root reserve")


def protected_backup_lock():
    descriptor = os.environ.get("JOBSEEK_POSTGRES_RESTORE_LOCK_FD", "")
    require(re.fullmatch(r"[0-9]{1,8}", descriptor), "Missing inherited PostgreSQL backup lock")
    fd = int(descriptor)
    held = os.fstat(fd)
    fixed = Path("/run/jobseek-data-backup-postgresql.lock").lstat()
    require(
        stat.S_ISREG(held.st_mode) and held.st_uid == 0 and held.st_nlink == 1
        and not held.st_mode & 0o022
        and (held.st_dev, held.st_ino) == (fixed.st_dev, fixed.st_ino),
        "The inherited PostgreSQL backup lock is not protected",
    )
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def restore_compressed(arguments):
    require(os.geteuid() == 0, "Compressed restore requires the existing root operator")
    lock_fd = protected_backup_lock()
    metadata = ROOT.stat()
    require(
        ROOT.resolve(strict=True) == ROOT and stat.S_ISDIR(metadata.st_mode)
        and metadata.st_uid == 0 and not metadata.st_mode & 0o022
        and metadata.st_dev == Path("/").stat().st_dev,
        "The compressed restore parent is not protected on the root filesystem",
    )
    require(root_free() > 48 * GIB, "Insufficient physical root space for compressed restore")
    require(memory_free() >= 5 * GIB and (os.cpu_count() or 0) >= 4, "Insufficient host capacity for compressed restore")
    os.umask(0o077)
    launching = False
    interrupted = False

    def request_cancel(number, frame):
        nonlocal interrupted
        if launching:
            interrupted = True
        else:
            interrupt(number, frame)

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, request_cancel)
    run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + str(secrets.randbits(64))
    work = Path(tempfile.mkdtemp(prefix=f"compressed-restore-{run_id}-", dir=ROOT))
    backing = work / "scratch.btrfs"
    mountpoint = work / "volume"
    loop = None
    child = None
    try:
        mountpoint.mkdir(mode=0o700)
        with backing.open("xb") as stream:
            stream.truncate(96 * GIB)
            os.fsync(stream.fileno())
        require(backing.stat().st_blocks * 512 <= 2**20, "Compressed restore backing is not sparse")
        run("/usr/sbin/mkfs.btrfs", "-q", "--nodiscard", "-m", "single", "-d", "single", str(backing))
        candidate = run("/usr/sbin/losetup", "--find", "--show", str(backing))
        require(re.fullmatch(r"/dev/loop[0-9]+", candidate), "Invalid compressed restore loop device")
        loop = candidate
        run("/usr/bin/mount", "-t", "btrfs", "-o", "nosuid,nodev,noexec,compress-force=zstd:1", loop, str(mountpoint))
        require(
            run("/usr/bin/findmnt", "-nro", "SOURCE", "--mountpoint", str(mountpoint)) == loop,
            "Compressed restore root does not match its loop device",
        )
        scratch = mountpoint / "restore-drills"
        scratch.mkdir(mode=0o700)
        launching = True
        try:
            child = subprocess.Popen(
                ["/usr/bin/nice", "-n", "10", "/usr/bin/ionice", "-c", "2", "-n", "7", "/bin/bash", *arguments],
                pass_fds=(lock_fd,),
                start_new_session=True,
                env={
                    **os.environ,
                    "JOBSEEK_POSTGRES_RESTORE_DRILL_DIR": str(scratch),
                    "JOBSEEK_POSTGRES_RESTORE_PHYSICAL_DIR": str(ROOT),
                    "JOBSEEK_POSTGRES_RESTORE_KEEP_FAILED": "false",
                    "JOBSEEK_POSTGRES_RESTORE_LIMIT_CPU": "true",
                    "JOBSEEK_POSTGRES_RESTORE_RUN_ID": run_id,
                },
            )
        finally:
            launching = False
        if interrupted:
            interrupt(None, None)
        wait_for_restore(child)
    finally:
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(signum, signal.SIG_IGN)
        if child is not None:
            stop(child)
            remove_owned_containers(run_id)
        mounted = run("/usr/bin/findmnt", "-nro", "SOURCE", "--mountpoint", str(mountpoint), check=False)
        if mounted:
            require(mounted == loop, "Compressed restore mount changed during cleanup")
            run("/usr/bin/umount", str(mountpoint))
        require(not os.path.ismount(mountpoint), "Compressed restore mount remains after cleanup")
        if child is not None:
            require(not owned_containers(run_id), "Isolated restore containers reappeared; retaining compressed scratch")
        if loop is not None:
            run("/usr/sbin/losetup", "-d", loop)
        if backing.exists():
            for _ in range(10):
                if not run(
                    "/usr/sbin/losetup", "--list", "--noheadings", "--output", "NAME",
                    "--associated", str(backing),
                ):
                    break
                time.sleep(0.5)
            else:
                raise RuntimeError("Compressed restore backing is still attached")
            backing.unlink()
        with suppress(FileNotFoundError):
            mountpoint.rmdir()
        work.rmdir()


try:
    restore_compressed(sys.argv[1:])
except (OSError, RuntimeError, subprocess.SubprocessError) as error:
    print(f"Compressed restore stopped: {error}", file=sys.stderr)
    raise SystemExit(1) from None
COMPRESSED_RESTORE
fi

restore_args=(--stanza=jobseek --pg1-path=/restore)
cold_size=""
cold_bind=()
cold_path=/restore-cold/jobseek_posting_archive
cold_host_path=/var/lib/jobseek-postgresql/cold-tablespaces/jobseek_posting_archive
if [[ "${1:-}" == --tablespace-restore ]]; then
  cold_size="${2:-}"
  [[ "$cold_size" =~ ^[1-9][0-9]{0,14}$ ]] || {
    echo "Expected the complete restore footprint in bytes after --tablespace-restore" >&2
    exit 2
  }
  restore_args+=(--tablespace-map="jobseek_posting_archive=$cold_path")
  shift 2
fi
if [[ "${1:-}" == --backup-consistency ]]; then
  [[ $# -eq 2 ]] || { echo "Expected one label for backup consistency" >&2; exit 2; }
  # The operator's exact backup proof requires all WAL through consistency.
  # Later WAL belongs to the separate archive replay drill.
  restore_args+=(--type=immediate --target-action=promote)
  shift
fi
[[ $# -le 1 ]] || { echo "Expected at most one backup label" >&2; exit 2; }
if [[ $# -eq 1 ]]; then
  BACKUP_LABEL="$1"
  [[ "$BACKUP_LABEL" =~ ^[A-Za-z0-9_-]{4,128}$ ]] || {
    echo "Invalid backup label" >&2
    exit 2
  }
  restore_args+=(--set="$BACKUP_LABEL")
fi
if [[ -n "$cold_size" && -z "${BACKUP_LABEL:-}" ]]; then
  echo "A tablespace restore requires an exact backup label" >&2
  exit 2
fi
if [[ -z "$cold_size" && -d "$cold_host_path" ]] &&
  compgen -G "$cold_host_path/PG_16_*" >/dev/null; then
  echo "Use --tablespace-restore with the verified footprint and backup label for cold archive backups" >&2
  exit 2
fi

IMAGE="${JOBSEEK_POSTGRES_BACKUP_IMAGE:-jobseek-postgres:16-pgbackrest}"
CONFIG_DIR="${JOBSEEK_POSTGRES_BACKUP_CONFIG:-/etc/jobseek-backup/postgresql}"
REPOSITORY_DIR="${JOBSEEK_POSTGRES_BACKUP_REPOSITORY:-/mnt/jobseek-postgresql-backups}"
BASE_DIR="${JOBSEEK_POSTGRES_RESTORE_DRILL_DIR:-/var/lib/jobseek-backup/postgresql/restore-drills}"
KEEP_FAILED="${JOBSEEK_POSTGRES_RESTORE_KEEP_FAILED:-false}"
RESTORE_MEMORY_LIMIT=4g
cpu_limit=()
if [[ "${JOBSEEK_POSTGRES_RESTORE_LIMIT_CPU:-false}" == true ]]; then
  cpu_limit=(--cpus 1.0)
fi
RUN_ID="${JOBSEEK_POSTGRES_RESTORE_RUN_ID:-$(date -u +%Y%m%dT%H%M%SZ)${RANDOM}}"
owner_label=()
if [[ -n "${JOBSEEK_POSTGRES_RESTORE_RUN_ID:-}" ]]; then
  [[ "$RUN_ID" =~ ^[0-9]{8}T[0-9]{6}Z[0-9]{1,20}$ ]] || exit 2
  owner_label=(--label "org.jobseek.postgresql.restore-run=$RUN_ID")
fi
CONTAINER="jobseek-postgresql-restore-${RUN_ID}"
RESTORE_CONTAINER="jobseek-postgresql-restore-load-${RUN_ID}"
DATA_DIR="$BASE_DIR/$RUN_ID"
SPOOL_DIR="$BASE_DIR/${RUN_ID}-spool"
COLD_DIR="$BASE_DIR/${RUN_ID}-cold"
COLD_DIR_CREATED=0
PHYSICAL_DIR=""
if [[ -n "$cold_size" ]]; then
  # A compressed or sparse scratch filesystem can report virtual free space.
  # Also guard its backing filesystem, which defaults to the host root.
  PHYSICAL_DIR="${JOBSEEK_POSTGRES_RESTORE_PHYSICAL_DIR:-/}"
fi
HEADROOM_FAILURE="$BASE_DIR/${RUN_ID}-headroom-failed"
HEADROOM_WATCH_PID=""
# Abort with 2 GiB of cleanup margin above the 8 GiB operational free floor.
# This sampled guard is an early abort, not a filesystem quota.
HEADROOM_STOP_BYTES=$((10 * 1024 * 1024 * 1024))

scratch_headroom_ok() {
  local available physical
  read -r available physical < <(python3 - "$BASE_DIR" "$PHYSICAL_DIR" <<'RESTORE_FREE_SPACE'
import os
import sys

def available_bytes(path):
    space = os.statvfs(path)
    return space.f_bavail * space.f_frsize

try:
    scratch = available_bytes(sys.argv[1])
    physical = available_bytes(sys.argv[2]) if sys.argv[2] else scratch
except OSError:
    raise SystemExit(1) from None
print(scratch, physical)
RESTORE_FREE_SPACE
  ) || return 1
  [[ "$available" =~ ^[0-9]+$ && "$physical" =~ ^[0-9]+$ ]] || return 1
  (( available >= HEADROOM_STOP_BYTES + ${1:-0} && physical >= HEADROOM_STOP_BYTES ))
}

require_headroom() {
  if [[ -e "$HEADROOM_FAILURE" ]] || ! scratch_headroom_ok; then
    echo "Restore drill scratch headroom is unavailable or below its stop threshold" >&2
    return 1
  fi
}

watch_headroom() {
  trap - EXIT
  trap 'exit 0' TERM INT HUP
  while scratch_headroom_ok; do sleep 1; done
  # Report pressure through the child's exit status even if the marker cannot
  # be written on the filesystem that just failed its headroom check.
  trap 'exit 75' TERM INT HUP
  echo "Restore drill stopped to preserve scratch filesystem headroom" >&2
  { : > "$HEADROOM_FAILURE"; } 2>/dev/null || true
  # Removing only this run's containers interrupts the foreground Docker command.
  # Repeat until cleanup to catch a container racing the phase-start check.
  while :; do
    timeout --signal=TERM --kill-after=2s 10s \
      docker rm -f "$RESTORE_CONTAINER" "$CONTAINER" >/dev/null 2>&1 || true
    sleep 1
  done
}

cleanup() {
  local rc=$?
  trap - EXIT
  local watch_rc=0
  if [[ -n "$HEADROOM_WATCH_PID" ]]; then
    kill "$HEADROOM_WATCH_PID" 2>/dev/null || true
    wait "$HEADROOM_WATCH_PID" 2>/dev/null || watch_rc=$?
  fi
  local headroom_failed=false
  if [[ "$watch_rc" -ne 0 || -e "$HEADROOM_FAILURE" ]] || ! scratch_headroom_ok; then
    headroom_failed=true
    rc=1
  fi
  if [[ "$rc" -ne 0 ]]; then
    docker inspect "$RESTORE_CONTAINER" --format \
      'restore_load_container status={{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}} error={{.State.Error}}' \
      2>/dev/null || true
    docker inspect "$CONTAINER" --format \
      'restore_container status={{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}} error={{.State.Error}}' \
      2>/dev/null || true
    docker logs --tail 100 "$RESTORE_CONTAINER" 2>/dev/null || true
    docker logs --tail 100 "$CONTAINER" 2>/dev/null || true
  fi
  docker rm -f "$RESTORE_CONTAINER" >/dev/null 2>&1 || true
  docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
  local remaining_containers
  if ! remaining_containers="$(docker container ls --all --format '{{.Names}}')"; then
    echo "Restore drill container removal could not be verified" >&2
    exit 1
  fi
  if [[ $'\n'"$remaining_containers"$'\n' == *$'\n'"$RESTORE_CONTAINER"$'\n'* || \
    $'\n'"$remaining_containers"$'\n' == *$'\n'"$CONTAINER"$'\n'* ]]; then
    echo "Restore drill container remains; retain data for operator recovery" >&2
    exit 1
  fi
  [[ "$DATA_DIR" == "$BASE_DIR"/* ]]
  [[ "$SPOOL_DIR" == "$BASE_DIR"/*-spool ]]
  [[ "$COLD_DIR" == "$BASE_DIR"/*-cold ]]
  rm -f "$HEADROOM_FAILURE" || rc=1
  if [[ "$rc" -ne 0 && "$KEEP_FAILED" == true && "$headroom_failed" == false ]]; then
    rm -rf "$SPOOL_DIR" || rc=1
    [[ ! -e "$SPOOL_DIR" ]] || rc=1
    echo "Retained failed restore drill data for diagnosis: $DATA_DIR" >&2
    if [[ -n "$cold_size" ]]; then
      echo "Retained failed restore drill tablespace for diagnosis: $COLD_DIR" >&2
    fi
    exit "$rc"
  fi
  rm -rf "$DATA_DIR" "$SPOOL_DIR" || rc=1
  [[ ! -e "$DATA_DIR" && ! -e "$SPOOL_DIR" ]] || rc=1
  if [[ "$COLD_DIR_CREATED" == 1 ]]; then
    rm -rf "$COLD_DIR" || rc=1
    [[ ! -e "$COLD_DIR" ]] || rc=1
  fi
  if [[ "$rc" -eq 0 ]]; then
    echo "PostgreSQL production backup restore and relation integrity drill passed"
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 124' TERM INT

test -s "$CONFIG_DIR/pgbackrest.conf"
mountpoint -q "$REPOSITORY_DIR"
[[ "$(findmnt -n -o FSTYPE "$REPOSITORY_DIR")" == cifs ]]
docker image inspect "$IMAGE" >/dev/null
docker container inspect "$CONTAINER" >/dev/null 2>&1 && {
  echo "Restore drill container already exists: $CONTAINER" >&2
  exit 1
}
docker container inspect "$RESTORE_CONTAINER" >/dev/null 2>&1 && {
  echo "Restore drill load container already exists: $RESTORE_CONTAINER" >&2
  exit 1
}
install -d -o 70 -g 70 -m 0700 "$DATA_DIR" "$SPOOL_DIR"
if [[ -n "$cold_size" ]]; then
  [[ ! -e "$COLD_DIR" && ! -L "$COLD_DIR" ]] || {
    echo "Restore drill tablespace directory already exists" >&2
    exit 1
  }
  scratch_headroom_ok "$cold_size" || {
    echo "Verified restore footprint exceeds available scratch capacity above the restore guard" >&2
    exit 1
  }
  mkdir -m 0700 "$COLD_DIR"
  COLD_DIR_CREATED=1
  install -d -o 70 -g 70 -m 0700 "$COLD_DIR"
  cold_bind=(--mount "type=bind,src=$COLD_DIR,dst=$cold_path")
fi
require_headroom
watch_headroom &
HEADROOM_WATCH_PID=$!

docker run --rm \
  --name "$RESTORE_CONTAINER" \
  --network none \
  --memory "$RESTORE_MEMORY_LIMIT" \
  ${cpu_limit[@]+"${cpu_limit[@]}"} \
  ${owner_label[@]+"${owner_label[@]}"} \
  --user 70:70 \
  --volume "$CONFIG_DIR:/etc/jobseek-backup:ro" \
  --volume "$CONFIG_DIR/pgbackrest.conf:/etc/pgbackrest/pgbackrest.conf:ro" \
  --volume "$REPOSITORY_DIR:$REPOSITORY_DIR" \
  --volume "$SPOOL_DIR:/var/spool/pgbackrest" \
  --volume "$DATA_DIR:/restore" \
  ${cold_bind[@]+"${cold_bind[@]}"} \
  "$IMAGE" \
  pgbackrest "${restore_args[@]}" restore

if [[ -n "$cold_size" ]]; then
  mapped=0
  for link in "$DATA_DIR"/pg_tblspc/*; do
    [[ -L "$link" && "$(readlink "$link")" == "$cold_path" ]] || {
      echo "Restore contains a tablespace outside the isolated archive mount" >&2
      exit 1
    }
    mapped=$((mapped + 1))
  done
  [[ "$mapped" -eq 1 ]] || { echo "Expected one mapped posting archive tablespace" >&2; exit 1; }
fi
require_headroom
docker run --detach \
  --name "$CONTAINER" \
  --network none \
  --memory "$RESTORE_MEMORY_LIMIT" \
  ${cpu_limit[@]+"${cpu_limit[@]}"} \
  ${owner_label[@]+"${owner_label[@]}"} \
  --restart no \
  --env PGDATA=/restore \
  --volume "$CONFIG_DIR:/etc/jobseek-backup:ro" \
  --volume "$CONFIG_DIR/pgbackrest.conf:/etc/pgbackrest/pgbackrest.conf:ro" \
  --volume "$REPOSITORY_DIR:$REPOSITORY_DIR" \
  --volume "$SPOOL_DIR:/var/spool/pgbackrest" \
  --volume "$DATA_DIR:/restore" \
  ${cold_bind[@]+"${cold_bind[@]}"} \
  "$IMAGE" \
  postgres \
    -c 'listen_addresses=' \
    -c 'archive_mode=off' \
    -c 'logging_collector=off' \
    -c 'log_destination=stderr' >/dev/null

require_headroom
for _ in $(seq 1 600); do
  require_headroom
  if docker exec "$CONTAINER" pg_isready -U crawler -d crawler >/dev/null 2>&1 && \
    [[ "$(docker exec "$CONTAINER" psql -U crawler -d crawler -Atc \
      'select pg_is_in_recovery()' 2>/dev/null)" == f ]]; then
    break
  fi
  if [[ "$(docker inspect "$CONTAINER" --format '{{.State.Running}}')" != true ]]; then
    echo "Restore drill PostgreSQL exited before becoming ready" >&2
    exit 1
  fi
  sleep 1
done
docker exec "$CONTAINER" pg_isready -U crawler -d crawler >/dev/null
readiness="$(docker exec "$CONTAINER" psql -U crawler -d crawler -v ON_ERROR_STOP=1 -Atc \
  "select current_setting('server_version'), pg_is_in_recovery(), current_setting('archive_mode')")"
[[ "$readiness" == "16.13|f|off" ]]
if [[ -n "$cold_size" ]]; then
  [[ "$(docker exec "$CONTAINER" psql -U crawler -d crawler -v ON_ERROR_STOP=1 -XAtc \
    "select pg_tablespace_location(oid) from pg_tablespace where spcname = 'jobseek_posting_archive'")" == "$cold_path" ]]
fi

require_headroom
docker exec "$CONTAINER" pg_amcheck \
  --username=crawler \
  --database=crawler \
  --install-missing \
  --jobs=1 \
  --on-error-stop \
  --parent-check

require_headroom
docker exec "$CONTAINER" psql -U crawler -d crawler -v ON_ERROR_STOP=1 -Atc \
  "select 'database_bytes=' || pg_database_size(current_database());
   select 'public_tables=' || count(*) from information_schema.tables
     where table_schema = 'public' and table_type = 'BASE TABLE';
   select 'companies=' || count(*) from company;
   select 'job_boards=' || count(*) from job_board;
   select 'job_postings=' || count(*) from job_posting;
   select 'active_job_postings=' || count(*) from job_posting where is_active;
   select 'invalid_job_postings=' || count(*) from job_posting
     where id is null or company_id is null or board_id is null or source_url is null;"
