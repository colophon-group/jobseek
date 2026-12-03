#!/usr/bin/env bash
# Enforce and prove the data-only ATS runner's dedicated egress boundary.
set -euo pipefail
umask 077

[[ "$(id -u)" -eq 0 ]] || { echo "ERROR: network helper requires root" >&2; exit 1; }
ACTION="${1:-ensure}"
NETWORK=jobseek-ats-inventory-egress
BRIDGE=br-jobseek-ats
EGRESS_CHAIN=JOBSEEK-ATS-EGRESS
INPUT_CHAIN=JOBSEEK-ATS-INPUT
STATE_ROOT=/var/lib/jobseek-ats-inventory
DEPLOY_SUCCESS=/home/deploy/.crawler-active-release/success.env
ENV_FILE=/home/deploy/.env
CRAWLER_LOCK=/run/lock/jobseek-crawler-mutation.lock
PROBE=/usr/local/libexec/jobseek-ats-inventory-network-probe
LEGACY_PROBE=/usr/local/libexec/jobseek-ats-inventory-network-probe-legacy.py
PROBE_CONTAINER=jobseek-ats-inventory-network-probe
ATTESTATION=/run/lock/jobseek-ats-inventory-network.verified
ENDPOINTS=""
ATTESTATION_TEMP=""
IPT=(iptables --wait 30)

select_probe_command() {
  host_marker="$(docker image inspect --format '{{with index .Config.Labels "org.jobseek.crawler.native-ats-host-tools"}}{{.}}{{end}}' "$1")" || return 1
  probe_mounts=(--mount "type=bind,src=$ENDPOINTS,dst=/run/probe/endpoints.json,readonly")
  case "$host_marker" in
    v1) probe_command=(/usr/local/bin/go-ats-inventory host-network-probe verify /run/probe/endpoints.json) ;;
    "")
      [[ -f "$LEGACY_PROBE" && ! -L "$LEGACY_PROBE" ]] || {
        echo "ERROR: retained-image network probe is unavailable" >&2
        return 1
      }
      probe_mounts+=(--mount "type=bind,src=$LEGACY_PROBE,dst=/run/probe/network-probe.py,readonly")
      probe_command=(/app/.venv/bin/python /run/probe/network-probe.py verify /run/probe/endpoints.json)
      ;;
    *) echo "ERROR: unsupported ATS host tools image contract" >&2; return 1 ;;
  esac
}

cleanup() {
  docker rm -f "$PROBE_CONTAINER" >/dev/null 2>&1 || true
  [[ -z "$ENDPOINTS" ]] || rm -f -- "$ENDPOINTS"
  [[ -z "$ATTESTATION_TEMP" ]] || rm -f -- "$ATTESTATION_TEMP"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

for command in date docker flock iptables mktemp runuser stat; do
  command -v "$command" >/dev/null || {
    echo "ERROR: required network command ${command} is unavailable" >&2
    exit 1
  }
done

open_shared_crawler_lock() {
  if [[ ! -e "$CRAWLER_LOCK" ]]; then
    runuser -u deploy -- /usr/local/libexec/jobseek-ats-inventory-host host-create-lock \
      "$CRAWLER_LOCK" 2>/dev/null || true
  fi
  [[ -f "$CRAWLER_LOCK" && ! -L "$CRAWLER_LOCK" ]] || return 1
  chown deploy:deploy "$CRAWLER_LOCK"
  chmod 0600 "$CRAWLER_LOCK"
  [[ "$(stat -c '%U:%G:%a' "$CRAWLER_LOCK")" == deploy:deploy:600 ]] || return 1
  exec 8<"$CRAWLER_LOCK"
}

remove_hook() {
  local parent="$1" interface="$2" target="$3"
  while "${IPT[@]}" -C "$parent" -i "$interface" -j "$target" 2>/dev/null; do
    "${IPT[@]}" -D "$parent" -i "$interface" -j "$target"
  done
}

remove_firewall() {
  remove_hook DOCKER-USER "$BRIDGE" "$EGRESS_CHAIN"
  remove_hook INPUT "$BRIDGE" "$INPUT_CHAIN"
  if "${IPT[@]}" -n -L "$EGRESS_CHAIN" >/dev/null 2>&1; then
    "${IPT[@]}" -F "$EGRESS_CHAIN"
    "${IPT[@]}" -X "$EGRESS_CHAIN"
  fi
  if "${IPT[@]}" -n -L "$INPUT_CHAIN" >/dev/null 2>&1; then
    "${IPT[@]}" -F "$INPUT_CHAIN"
    "${IPT[@]}" -X "$INPUT_CHAIN"
  fi
}

teardown() {
  rm -f "$ATTESTATION"
  if docker network inspect "$NETWORK" >/dev/null 2>&1; then
    # Docker refuses this atomically while a container is attached. Keep the
    # firewall hooks in place until removal succeeds so a failed teardown can
    # never strand an attached parser on an unfiltered bridge.
    docker network rm "$NETWORK" >/dev/null || {
      echo "ERROR: refusing to tear down an in-use ATS inventory network" >&2
      exit 1
    }
  fi
  remove_firewall
}

if [[ "$ACTION" == teardown ]]; then
  teardown
  exit 0
fi
[[ "$ACTION" == ensure ]] || { echo "ERROR: usage: $0 <ensure|teardown>" >&2; exit 2; }
rm -f "$ATTESTATION"
[[ -x "$PROBE" ]] || { echo "ERROR: ATS network probe is unavailable" >&2; exit 1; }
[[ -r "$ENV_FILE" && ! -L "$ENV_FILE" ]] || {
  echo "ERROR: crawler environment is unavailable for boundary verification" >&2
  exit 1
}
[[ "$(docker info --format '{{.FirewallBackend.Driver}}')" == iptables ]] || {
  echo "ERROR: ATS inventory boundary requires Docker's iptables firewall backend" >&2
  exit 1
}

if ! docker network inspect "$NETWORK" >/dev/null 2>&1; then
  docker network create \
    --driver bridge \
    --opt "com.docker.network.bridge.name=$BRIDGE" \
    --opt com.docker.network.bridge.enable_icc=false \
    --label jobseek.maintenance.operation=ats-inventory \
    --label jobseek.maintenance.issue=6190 \
    "$NETWORK" >/dev/null
fi
docker rm -f "$PROBE_CONTAINER" >/dev/null 2>&1 || true
[[ "$(docker network inspect --format '{{.Driver}}' "$NETWORK")" == bridge ]]
[[ "$(docker network inspect --format '{{.EnableIPv6}}' "$NETWORK")" == false ]]
[[ "$(docker network inspect --format '{{.Internal}}' "$NETWORK")" == false ]]
[[ "$(docker network inspect --format '{{index .Options "com.docker.network.bridge.name"}}' "$NETWORK")" == "$BRIDGE" ]]
[[ "$(docker network inspect --format '{{index .Options "com.docker.network.bridge.enable_icc"}}' "$NETWORK")" == false ]]
[[ "$(docker network inspect --format '{{index .Labels "jobseek.maintenance.operation"}}' "$NETWORK")" == ats-inventory ]]
[[ "$(docker network inspect --format '{{len .Containers}}' "$NETWORK")" == 0 ]] || {
  echo "ERROR: ATS inventory network has an unexpected attached container" >&2
  exit 1
}
gateway="$(docker network inspect --format '{{range .IPAM.Config}}{{.Gateway}}{{end}}' "$NETWORK")"
[[ "$gateway" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || {
  echo "ERROR: ATS inventory bridge has no IPv4 gateway" >&2
  exit 1
}

ENDPOINTS="$(mktemp /run/lock/jobseek-ats-inventory-network.XXXXXX)"
chmod 0600 "$ENDPOINTS"
open_shared_crawler_lock
# Reconciliation can hold this lock for more than fifteen minutes. Give a
# queued deploy time to finish before reading the committed release.
flock -w 1500 8 || {
  echo "ERROR: timed out waiting for crawler state before network verification" >&2
  exit 1
}
"$PROBE" build --env-file "$ENV_FILE" --gateway "$gateway" --output "$ENDPOINTS"
release_file="$DEPLOY_SUCCESS"
[[ ! -e "$STATE_ROOT/acceptance-crawler.env" ]] || \
  release_file="$STATE_ROOT/acceptance-crawler.env"
mapfile -t image_refs < <(sed -n 's/^CRAWLER_IMAGE_REF=//p' "$release_file" 2>/dev/null)
[[ ${#image_refs[@]} -eq 1 && "${image_refs[0]}" =~ ^ghcr\.io/colophon-group/jobseek-crawler@sha256:[0-9a-f]{64}$ ]] || {
  echo "ERROR: committed crawler image is unavailable for network verification" >&2
  exit 1
}
flock -u 8

image="${image_refs[0]}"
select_probe_command "$image"

remove_firewall
"${IPT[@]}" -N "$EGRESS_CHAIN"
"${IPT[@]}" -N "$INPUT_CHAIN"
for cidr in \
  0.0.0.0/8 \
  10.0.0.0/8 \
  100.64.0.0/10 \
  127.0.0.0/8 \
  169.254.0.0/16 \
  172.16.0.0/12 \
  192.0.0.0/24 \
  192.0.2.0/24 \
  192.168.0.0/16 \
  198.18.0.0/15 \
  198.51.100.0/24 \
  203.0.113.0/24 \
  224.0.0.0/4 \
  240.0.0.0/4; do
  "${IPT[@]}" -A "$EGRESS_CHAIN" -d "$cidr" -j REJECT
done
"${IPT[@]}" -A "$EGRESS_CHAIN" -p tcp --dport 443 -j ACCEPT
"${IPT[@]}" -A "$EGRESS_CHAIN" -p udp --dport 53 -j ACCEPT
"${IPT[@]}" -A "$EGRESS_CHAIN" -p tcp --dport 53 -j ACCEPT
"${IPT[@]}" -A "$EGRESS_CHAIN" -j REJECT
"${IPT[@]}" -A "$INPUT_CHAIN" -j REJECT
"${IPT[@]}" -I DOCKER-USER 1 -i "$BRIDGE" -j "$EGRESS_CHAIN"
"${IPT[@]}" -I INPUT 1 -i "$BRIDGE" -j "$INPUT_CHAIN"

docker run --rm \
  --name "$PROBE_CONTAINER" \
  --network "$NETWORK" \
  --dns 1.1.1.1 \
  --dns 1.0.0.1 \
  --read-only \
  --cap-drop ALL \
  --security-opt no-new-privileges \
  --memory 96m \
  --cpus 0.25 \
  --pids-limit 32 \
  "${probe_mounts[@]}" \
  --entrypoint "${probe_command[0]}" \
  "$image" \
  "${probe_command[@]:1}"

network_id="$(docker network inspect --format '{{.Id}}' "$NETWORK")"
[[ "$network_id" =~ ^[0-9a-f]{64}$ ]] || {
  echo "ERROR: ATS inventory network ID is invalid" >&2
  exit 1
}
ATTESTATION_TEMP="$(mktemp /run/lock/jobseek-ats-inventory-network-verified.XXXXXX)"
printf 'NETWORK_ID=%s\nVERIFIED_AT=%s\n' "$network_id" "$(date +%s)" \
  >"$ATTESTATION_TEMP"
chown root:deploy "$ATTESTATION_TEMP"
chmod 0640 "$ATTESTATION_TEMP"
mv "$ATTESTATION_TEMP" "$ATTESTATION"
ATTESTATION_TEMP=""
