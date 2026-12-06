#!/usr/bin/env bash
# Sourced by the selected deployment; immutable binaries arrive with its specs.
initialize_native_deploy_tools() {
  local architecture directory expected name
  local expected_revision="${2:-${JOBSEEK_DEPLOY_REVISION:-}}"
  case "$(uname -m)" in
    x86_64) architecture=amd64 ;;
    aarch64 | arm64) architecture=arm64 ;;
    *) echo "ERROR: native deployment tool architecture is unsupported" >&2; return 1 ;;
  esac
  directory="${1:-$INCOMING_DIR/scripts}"
  for name in crawler-deploy-tools.source crawler-deploy-tools.sha256 crawler-deploy-tools-amd64 crawler-deploy-tools-arm64; do
    [[ -f "$directory/$name" && ! -L "$directory/$name" ]] || {
      echo "ERROR: native deployment artifact is unavailable or unsafe" >&2; return 1;
    }
  done
  expected="$(cat "$directory/crawler-deploy-tools.source")"
  [[ "$expected" =~ ^[0-9a-f]{40}$ && "$expected" == "$expected_revision" ]] || {
    echo "ERROR: native deployment tool source differs" >&2; return 1;
  }
  # Only the two reviewed artifact names may be verified from this manifest.
  [[ "$(wc -l <"$directory/crawler-deploy-tools.sha256")" -eq 2 ]] && \
    LC_ALL=C grep -Eq '^[0-9a-f]{64}  crawler-deploy-tools-amd64$' "$directory/crawler-deploy-tools.sha256" && \
    LC_ALL=C grep -Eq '^[0-9a-f]{64}  crawler-deploy-tools-arm64$' "$directory/crawler-deploy-tools.sha256" || {
      echo "ERROR: native deployment artifact manifest differs" >&2; return 1;
    }
  (cd "$directory" && sha256sum --strict --status -c crawler-deploy-tools.sha256) || {
    echo "ERROR: native deployment artifact digest differs" >&2; return 1;
  }
  NATIVE_DEPLOY_TOOLS="$directory/crawler-deploy-tools-$architecture"
  [[ "$(env -i "$NATIVE_DEPLOY_TOOLS" --build-info)" == "{\"source_revision\":\"$expected\"}" ]] || {
    echo "ERROR: compiled deployment source differs" >&2; return 1;
  }
}

run_native_postgresql_preflight() {
  env -i "GRAFANA_PROM_URL=$GRAFANA_PROM_URL" \
    "GRAFANA_PROM_USERNAME=$GRAFANA_PROM_USERNAME" \
    "GRAFANA_PROM_PASSWORD=$GRAFANA_PROM_PASSWORD" \
    "$NATIVE_DEPLOY_TOOLS" postgresql-preflight
}

run_native_host_hygiene() {
  env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin "$NATIVE_DEPLOY_TOOLS" host-hygiene
}

# The digest-pinned image advertises its supported recovery CLI. Never infer
# support from the failed incoming release or fall back after a command fails.
crawler_image_maintenance_backend() {
  local image="$1" capability
  [[ "$image" =~ ^ghcr\.io/[^/]+/jobseek-crawler@sha256:[0-9a-f]{64}$ ]] || {
    echo "ERROR: maintenance image must be immutable" >&2; return 1;
  }
  capability="$(docker image inspect --format '{{index .Config.Labels "org.jobseek.crawler.native-maintenance"}}' "$image")" || {
    echo "ERROR: maintenance image capability is unavailable" >&2; return 1;
  }
  case "$capability" in
    v1) printf '%s\n' native ;;
    ''|'<no value>') printf '%s\n' legacy ;;
    *) echo "ERROR: maintenance image capability is unsupported" >&2; return 1 ;;
  esac
}

# Select the process topology from the exact image's advertised contract.
# Native maintenance alone also exists in historical Python worker images.
crawler_image_runtime_backend() {
  local image="$1" capability
  [[ "$image" =~ ^ghcr\.io/[^/]+/jobseek-crawler@sha256:[0-9a-f]{64}$ ]] || {
    echo "ERROR: runtime image must be immutable" >&2; return 1;
  }
  capability="$(docker image inspect --format '{{index .Config.Labels "org.jobseek.crawler.default-native-runtime"}}' "$image")" || {
    echo "ERROR: runtime image capability is unavailable" >&2; return 1;
  }
  case "$capability" in
    v1) printf '%s\n' go ;;
    ''|'<no value>') printf '%s\n' legacy ;;
    *) echo "ERROR: runtime image capability is unsupported" >&2; return 1 ;;
  esac
}

# Images whose registry sync limits board disables accept --restore,
# --allow-board-disables and --refusal-dispatch. Older images accept none.
crawler_image_registry_guard() {
  local image="$1" capability
  [[ "$image" =~ ^ghcr\.io/[^/]+/jobseek-crawler@sha256:[0-9a-f]{64}$ ]] || {
    echo "ERROR: registry sync image must be immutable" >&2; return 1;
  }
  capability="$(docker image inspect --format '{{index .Config.Labels "org.jobseek.crawler.registry-disable-guard"}}' "$image")" || {
    echo "ERROR: registry sync image capability is unavailable" >&2; return 1;
  }
  case "$capability" in
    v1) printf '%s\n' guarded ;;
    ''|'<no value>') printf '%s\n' legacy ;;
    *) echo "ERROR: registry sync image capability is unsupported" >&2; return 1 ;;
  esac
}

# Exit status of a registry sync that refused before any write.
REGISTRY_SYNC_REFUSED_STATUS=65

# The guarded-publication ledger lists "<generation name> <data contract>" for
# every release generation whose exact CSV tree a guarded forward sync
# committed. Only a listed generation may be restored without a limit.
guarded_generation_contract() {
  local generation="$1" manifest="$1/release.manifest" files="$1/data-files.sha256"
  local -a contracts=() digests=()
  [[ -d "$generation" && ! -L "$generation" && -f "$manifest" && ! -L "$manifest" && \
    -f "$files" && ! -L "$files" && "${generation##*/}" =~ ^[A-Za-z0-9._-]+$ ]] || return 1
  mapfile -t contracts < <(sed -n 's/^DATA_CONTRACT_SHA256=//p' "$manifest")
  mapfile -t digests < <(sed -n 's/^DATA_FILES_SHA256=//p' "$manifest")
  (( ${#contracts[@]} == 1 && ${#digests[@]} == 1 )) || return 1
  [[ "${contracts[0]}" =~ ^[0-9a-f]{64}$ && "${contracts[0]}" == "${digests[0]}" && \
    "${contracts[0]}" == "$(sha256sum "$files" | awk '{print $1}')" ]] || return 1
  printf '%s\n' "${contracts[0]}"
}

record_guarded_publication() {
  local ledger="$1" generation="$2" contract temporary
  contract="$(guarded_generation_contract "$generation")" || {
    echo "ERROR: guarded publication evidence is unavailable or inconsistent" >&2; return 1;
  }
  [[ ! -L "$ledger" && ( ! -e "$ledger" || -f "$ledger" ) ]] || return 1
  temporary="$(mktemp "${ledger}.XXXXXX")" || return 1
  chmod 0600 "$temporary" || { rm -f -- "$temporary"; return 1; }
  # Keep the newest entries; retention never keeps this many generations.
  { if [[ -f "$ledger" ]]; then tail -n 255 "$ledger"; fi
    printf '%s %s\n' "${generation##*/}" "$contract"; } >"$temporary" || {
    rm -f -- "$temporary"; return 1;
  }
  env -i "$NATIVE_DEPLOY_TOOLS" journal-publish "$temporary" "$ledger" "${ledger%/*}" || {
    rm -f -- "$temporary"; return 1;
  }
}

# Succeeds only for an exact, digest-verified generation that the ledger
# records as published through the guarded path.
guarded_publication_restorable() {
  local ledger="$1" generation="$2" contract
  [[ -f "$ledger" && ! -L "$ledger" ]] || return 1
  contract="$(guarded_generation_contract "$generation")" || return 1
  env -i "$NATIVE_DEPLOY_TOOLS" csv-verify "$generation/data" "$generation/data-files.sha256" \
    >/dev/null 2>&1 || return 1
  grep -Fxq -- "${generation##*/} $contract" "$ledger"
}
