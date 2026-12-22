from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import stat
import subprocess
import tarfile
from pathlib import Path

import pytest
import yaml

DEPLOY_SH = Path(__file__).resolve().parent.parent / "deploy.sh"
DEPLOY_HELPERS_SH = Path(__file__).resolve().parent.parent / "deploy_helpers.sh"
DOCKERFILE = Path(__file__).resolve().parent.parent / "Dockerfile"
DOCKERIGNORE = Path(__file__).resolve().parent.parent / ".dockerignore"
COMPOSE_FILE = Path(__file__).resolve().parent.parent / "docker-compose.yml"
ROLLBACK_POOL_OVERRIDE = (
    Path(__file__).resolve().parent.parent / "rollback-pool-budget.override.yml"
)
DEPLOY_WORKFLOW = (
    Path(__file__).resolve().parents[3] / ".github/workflows/deploy-crawler-browser.yml"
)
MURMUR_DEPLOY_WORKFLOW = (
    Path(__file__).resolve().parents[3] / ".github/workflows/deploy-murmur-shim.yml"
)
SYNC_DATA_WORKFLOW = Path(__file__).resolve().parents[3] / ".github/workflows/sync-data.yml"
CSV_SYNC_HOST = Path(__file__).resolve().parents[3] / "scripts/crawler-csv-sync-host.sh"
BRIDGE_VERIFIER = Path(__file__).resolve().parents[3] / "scripts/verify-crawler-release-bridge.py"
POSTGRES_PREFLIGHT = (
    Path(__file__).resolve().parent.parent / "scripts/postgresql-operational-preflight.py"
)
REPO_ROOT = Path(__file__).resolve().parents[3]
AGENTS_MD = Path(__file__).resolve().parent.parent / "AGENTS.md"
DEPLOY_SPEC_PRESENCE_NAME = ".jobseek-deploy-spec-presence-v1"


@pytest.fixture(scope="module")
def native_deploy_tools_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    binary = tmp_path_factory.mktemp("native-deploy-tools") / "crawler-deploy-tools"
    result = subprocess.run(
        [
            "go",
            "build",
            "-trimpath",
            "-ldflags",
            "-X main.sourceRevision=" + "c" * 40,
            "-o",
            str(binary),
            ".",
        ],
        cwd=REPO_ROOT / "apps/crawler/go/deploy-tools",
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return binary


@pytest.fixture
def bind_native_deployment_fixture(
    native_deploy_tools_binary: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NATIVE_DEPLOY_TOOLS", str(native_deploy_tools_binary))


@pytest.fixture(scope="module")
def native_csv_tools_directory(
    native_deploy_tools_binary: Path, tmp_path_factory: pytest.TempPathFactory
) -> Path:
    directory = tmp_path_factory.mktemp("native-csv-tools")
    names = ("crawler-deploy-tools-amd64", "crawler-deploy-tools-arm64")
    for name in names:
        shutil.copyfile(native_deploy_tools_binary, directory / name)
        (directory / name).chmod(0o755)
    shutil.copyfile(
        REPO_ROOT / "apps/crawler/scripts/native-deploy-tools.sh",
        directory / "native-deploy-tools.sh",
    )
    (directory / "crawler-deploy-tools.source").write_text("c" * 40 + "\n")
    (directory / "crawler-deploy-tools.sha256").write_text(
        "".join(
            f"{hashlib.sha256((directory / name).read_bytes()).hexdigest()}  {name}\n"
            for name in names
        )
    )
    return directory


@pytest.fixture(autouse=True)
def bind_native_csv_artifacts(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Filesystem deployment regressions use the real source-bound executable.
    # Static documentation/workflow checks run before Go is installed.
    if "tmp_path" not in request.fixturenames:
        return
    directory = request.getfixturevalue("native_csv_tools_directory")
    monkeypatch.setenv("JOBSEEK_CSV_NATIVE_TOOL_DIR", str(directory))
    monkeypatch.setenv("JOBSEEK_CSV_TOOL_REVISION", "c" * 40)
    monkeypatch.setenv("NATIVE_DEPLOY_TOOLS", str(directory / "crawler-deploy-tools-arm64"))


def _create_deploy_spec_rollback_archive(
    archive_path: Path,
    entries: dict[str, tuple[bytes, int] | None],
) -> None:
    manifest_lines = ["DEPLOY_SPEC_PRESENCE_FORMAT_VERSION=1"]
    for name, entry in entries.items():
        if entry is None:
            manifest_lines.append(f"ABSENT - - {name}")
        else:
            content, mode = entry
            manifest_lines.append(f"PRESENT {hashlib.sha256(content).hexdigest()} {mode:o} {name}")
    manifest = ("\n".join(manifest_lines) + "\n").encode()
    with tarfile.open(archive_path, "w") as archive:
        manifest_info = tarfile.TarInfo(DEPLOY_SPEC_PRESENCE_NAME)
        manifest_info.size = len(manifest)
        manifest_info.mode = 0o600
        archive.addfile(manifest_info, io.BytesIO(manifest))
        for name, entry in entries.items():
            if entry is None:
                continue
            content, mode = entry
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mode = mode
            archive.addfile(info, io.BytesIO(content))


def test_deploy_preflights_disk_before_pull_and_quiesce() -> None:
    script = DEPLOY_SH.read_text()

    preflight = script.index("\nensure_deploy_disk_headroom\n")
    pull = script.index("\npull_deploy_images\n")
    quiesce = script.index("\nstop_crawler_services 60")

    assert preflight < pull < quiesce


def test_deploy_transport_allows_full_collection_schema_alters() -> None:
    workflow = yaml.safe_load(DEPLOY_WORKFLOW.read_text())
    deploy_step = next(
        step for step in workflow["jobs"]["deploy"]["steps"] if step.get("name") == "Deploy via SSH"
    )

    assert deploy_step["with"]["command_timeout"] == "3h"


def test_deploy_validates_environment_proxy_secret_before_host_mutation() -> None:
    workflow = yaml.safe_load(DEPLOY_WORKFLOW.read_text())
    deploy_job = workflow["jobs"]["deploy"]
    steps = deploy_job["steps"]
    names = [step.get("name") for step in steps]
    validation = next(
        step
        for step in steps
        if step.get("name") == "Validate environment-scoped runtime proxy secret"
    )

    assert names.index("Log in to GHCR (read-only deploy token)") < names.index(
        "Validate environment-scoped runtime proxy secret"
    )
    assert names.index("Validate environment-scoped runtime proxy secret") < names.index(
        "Build exact pre-deploy CSV rollback candidate"
    )
    assert names.index("Validate environment-scoped runtime proxy secret") < names.index(
        "Copy exact pre-deploy CSV rollback candidate"
    )
    assert names.index("Validate environment-scoped runtime proxy secret") < names.index(
        "Deploy via SSH"
    )
    assert deploy_job["environment"] == "production"
    assert validation["env"] == {
        "IMAGE": (
            "ghcr.io/${{ github.repository_owner }}/jobseek-crawler@"
            "${{ needs.build.outputs.slim_digest }}"
        ),
        "PROXY_PROVIDER": "${{ secrets.PROXY_PROVIDER }}",
        "WEBSHARE_PROXY_URLS": "${{ secrets.WEBSHARE_PROXY_URLS }}",
        "WEBSHARE_PROXY_URL": "${{ secrets.WEBSHARE_PROXY_URL }}",
    }
    assert "go-ordinary-worker --proxy-preflight" in validation["run"]
    assert "WEBSHARE_API_KEY" not in validation["run"]


def test_deploy_refreshes_short_lived_ghcr_auth_before_release_mutation() -> None:
    script = DEPLOY_SH.read_text()
    workflow = yaml.safe_load(DEPLOY_WORKFLOW.read_text())
    jobs = workflow["jobs"]
    deploy_step = next(
        step for step in jobs["deploy"]["steps"] if step.get("name") == "Deploy via SSH"
    )
    required = script.partition("required_vars=(")[2].partition(")")[0]
    assert "GHCR_PULL_USERNAME" in required
    assert "GHCR_PULL_TOKEN" in required
    credential_setup = script[
        script.index("initialize_ghcr_docker_config() {") : script.index(
            "stop_maintenance_window() {"
        )
    ]
    assert 'mktemp -d "${DEPLOY_DIR}/.ghcr-docker-config.XXXXXX"' in credential_setup
    assert 'chmod 0700 "$GHCR_DOCKER_CONFIG"' in credential_setup
    assert 'export DOCKER_CONFIG="$GHCR_DOCKER_CONFIG"' in credential_setup
    assert "docker login ghcr.io" in credential_setup
    assert "unset GHCR_PULL_TOKEN GHCR_PULL_USERNAME" in credential_setup
    assert "trap 'cleanup_ghcr_docker_config_on_exit $?' EXIT" in credential_setup

    initialize = script.index("\ninitialize_ghcr_docker_config\n")
    snapshot = script.index("\nif ! snapshot_active_deploy_specs; then\n")
    activation = script.index("\nactivate_staged_deploy_specs\n", snapshot)
    bootstrap = script.index("\n  --bootstrap-current \\", activation)
    pull = script.index("\npull_deploy_images\n")
    assert initialize < snapshot < activation < bootstrap < pull

    rollback_compose = script[
        script.index("rollback_compose() {") : script.index("rollback_compose_service_ready() {")
    ]
    rollback = (
        DEPLOY_HELPERS_SH.read_text()
        + "\n"
        + script[script.index("rollback_deploy() {") : script.index("arm_deploy_rollback() {")]
    )
    disarm_start = script.index("disarm_deploy_rollback() {")
    disarm = script[disarm_start : script.index("compose_service_ready() {", disarm_start)]
    assert 'clean_environment+=("DOCKER_CONFIG=$DOCKER_CONFIG")' in rollback_compose
    assert (
        'clean_environment+=("WEB_DATABASE_URL=$ROLLBACK_SYNC_WEB_DATABASE_URL")'
        in rollback_compose
    )
    assert "trap 'cleanup_ghcr_docker_config_on_exit $?' EXIT" in rollback
    assert disarm.index("cleanup_ghcr_docker_config") < disarm.index("trap - ERR EXIT")

    forwarded = deploy_step["with"]["envs"].split(",")
    assert "GHCR_PULL_USERNAME" in forwarded
    assert "GHCR_PULL_TOKEN" in forwarded
    assert deploy_step["env"]["GHCR_PULL_USERNAME"] == "${{ github.actor }}"
    assert deploy_step["env"]["GHCR_PULL_TOKEN"] == "${{ github.token }}"
    assert jobs["build"]["permissions"]["packages"] == "write"
    assert jobs["preflight"]["permissions"] == {"contents": "read"}
    assert "company-og" not in jobs
    assert jobs["build"]["needs"] == "preflight"
    assert jobs["deploy"]["permissions"]["packages"] == "read"
    assert "actions" not in jobs["deploy"]["permissions"]
    assert jobs["promote"]["permissions"]["packages"] == "write"
    assert set(jobs["deploy"]["needs"]) == {"preflight", "build"}
    assert set(jobs["promote"]["needs"]) == {"build", "deploy"}

    env_start = script.index('cat > "$ENV_FILE"')
    persisted_env = script[env_start : script.index("EOF", env_start)]
    assert "GHCR_PULL_USERNAME" not in persisted_env
    assert "GHCR_PULL_TOKEN" not in persisted_env


@pytest.mark.usefixtures("bind_native_deployment_fixture")
def test_deploy_removes_transaction_scoped_ghcr_auth_on_success_and_failure(
    tmp_path: Path,
) -> None:
    script = DEPLOY_SH.read_text()
    credential_support = script[
        script.index("cleanup_ghcr_docker_config() {") : script.index("stop_maintenance_window() {")
    ]
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    _write_executable(
        binary_dir / "docker",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "cat >/dev/null\n"
        'test "$1" = login\n'
        'test "$2" = ghcr.io\n'
        'test -d "$DOCKER_CONFIG"\n'
        'printf "{}\\n" >"$DOCKER_CONFIG/config.json"\n'
        'exit "${DOCKER_LOGIN_EXIT:-0}"\n',
    )
    harness = "\n".join(
        (
            "set -Eeuo pipefail",
            'DEPLOY_DIR="$TEST_DEPLOY_DIR"',
            'GHCR_DOCKER_CONFIG=""',
            'GHCR_PULL_USERNAME="github-actions[bot]"',
            'GHCR_PULL_TOKEN="short-lived-token"',
            credential_support,
            "initialize_ghcr_docker_config",
            'test -z "${GHCR_PULL_USERNAME+x}"',
            'test -z "${GHCR_PULL_TOKEN+x}"',
            'test -f "$DOCKER_CONFIG/config.json"',
        )
    )

    for login_exit in (0, 91):
        case_dir = tmp_path / f"case-{login_exit}"
        case_dir.mkdir()
        result = subprocess.run(
            ["bash", "-c", harness],
            check=False,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PATH": f"{binary_dir}:{os.environ['PATH']}",
                "TEST_DEPLOY_DIR": str(case_dir),
                "DOCKER_LOGIN_EXIT": str(login_exit),
            },
        )
        assert result.returncode == (0 if login_exit == 0 else 1), result.stderr
        assert list(case_dir.glob(".ghcr-docker-config.*")) == []


def test_deploy_quiesces_writers_before_migrations_and_schema_sync() -> None:
    script = DEPLOY_SH.read_text()

    quiesce = script.index("\nstop_crawler_services 60")
    migrate = script.index("  --migrate-local\n")
    migration_command = script[script.rfind("docker run --rm", 0, migrate) : migrate]
    assert "--entrypoint /usr/local/bin/go-typesense-exporter" in migration_command
    assert "-e LOCAL_DATABASE_URL" in migration_command
    assert "-e CRAWLER_DB_ROLE=deploy-migrate" in migration_command
    assert '"${MAINTENANCE_PROVENANCE_LABELS[@]}"' in migration_command
    assert '"$CRAWLER_IMAGE_REF"' in migration_command
    assert "alembic -c src/migrations/alembic.ini upgrade head" not in script
    migration_cutover = script.index("MIGRATION_CUTOVER_REACHED=1", migrate)
    typesense_schema = script.index("go-typesense-exporter --setup-schemas")
    pre_sync_reap = script.index(
        "drain_expired_worker_leases deploy-pre-sync-reap", typesense_schema
    )
    sync = script.index("go-typesense-exporter --sync-registry", typesense_schema)
    nw_cutover = script.index("go-typesense-exporter --repair-nw-provider-cutover")
    umantis_cutover = script.index(
        "repair_umantis_identity_cutover deploy-umantis-identity-cutover",
        nw_cutover,
    )
    route_cutover = script.index(
        "repair_worker_route_cutover deploy-worker-route-cutover", umantis_cutover
    )
    restart = script.index('docker compose up -d "${CRAWLER_STACK_SERVICES[@]}"', route_cutover)

    assert (
        quiesce
        < migrate
        < migration_cutover
        < typesense_schema
        < pre_sync_reap
        < sync
        < nw_cutover
        < umantis_cutover
        < route_cutover
        < restart
    )


def test_operational_sync_entrypoints_are_local_and_typesense_only() -> None:
    script = DEPLOY_SH.read_text()
    sync_workflow = SYNC_DATA_WORKFLOW.read_text()
    sync_host = CSV_SYNC_HOST.read_text()

    forward = script[script.index("FORWARD_SYNC_STARTED=1") :]
    assert "forward_sync_command=(go-typesense-exporter --sync-registry)" in script
    assert '"${forward_sync_command[@]}"' in forward
    assert "forward_sync_command+=(--require-native)" in script
    assert "uv run --no-sync crawler sync\n" not in forward
    assert "command_args=(go-typesense-exporter --sync-registry)" in sync_host
    assert "uv run --no-sync crawler sync" not in sync_host
    assert "--legacy-mirror" not in script
    assert "--legacy-mirror" not in sync_workflow
    assert "--legacy-mirror" not in sync_host


def test_production_env_omits_all_web_database_credentials() -> None:
    script = DEPLOY_SH.read_text()
    workflow = DEPLOY_WORKFLOW.read_text()
    compose = yaml.safe_load(COMPOSE_FILE.read_text())
    common_env = compose["x-common-env"]

    assert re.search(r"^DATABASE_URL=", script, re.MULTILINE) is None
    assert "DATABASE_URL_UNPOOLED" not in script
    assert "WEB_DATABASE_URL=${WEB_DATABASE_URL}" not in script
    required = script.partition("required_vars=(")[2].partition(")")[0]
    assert "WEB_DATABASE_URL" not in required
    assert "JOBSEEK_DEPLOY_REVISION=${JOBSEEK_DEPLOY_REVISION}" in script
    assert "WEB_DATABASE_URL: ${{ secrets.DATABASE_URL_UNPOOLED }}" not in workflow
    deploy_step = next(
        step
        for step in yaml.safe_load(workflow)["jobs"]["deploy"]["steps"]
        if step.get("name") == "Deploy via SSH"
    )
    assert "WEB_DATABASE_URL" not in deploy_step["with"]["envs"].split(",")
    assert "WEB_DATABASE_URL" not in deploy_step["env"]
    assert "DATABASE_URL" not in common_env
    assert "WEB_DATABASE_URL" not in common_env
    for service in ("worker-1", "ordinary-go", "lease-reaper", "exporter", "drain"):
        environment = compose["services"][service]["environment"]
        assert "DATABASE_URL" not in environment
        assert "WEB_DATABASE_URL" not in environment

    # Migration/schema/sync one-offs receive no web-owned credential. The only
    # remaining deploy-script compatibility path is a rollback to an older
    # release that still persisted and needed that value.
    forward_deploy = script[script.index("# ── Write env file") :]
    assert "WEB_DATABASE_URL" not in forward_deploy
    assert "env -i \\\n" in script


def test_csv_sync_filters_the_host_environment_to_required_boundaries() -> None:
    workflow = SYNC_DATA_WORKFLOW.read_text()
    sync_host = CSV_SYNC_HOST.read_text()

    assert "RUNTIME_ENV_ROOT=${JOBSEEK_RUNTIME_ENV_ROOT:-/run/lock}" in sync_host
    assert 'mktemp "${RUNTIME_ENV_ROOT}/jobseek-csv-sync-env.XXXXXX"' in sync_host
    assert "chmod 0600" in sync_host
    assert '--env-file "$RUNTIME_ENV"' in sync_host
    assert "--env-file /home/deploy/.env" not in workflow
    assert "--env-file /home/deploy/.env" not in sync_host
    assert re.search(r"\bDATABASE_URL\b", sync_host) is None
    for key in (
        "LOCAL_DATABASE_URL",
        "TYPESENSE_HOST",
        "TYPESENSE_PORT",
        "TYPESENSE_PROTOCOL",
        "TYPESENSE_OPERATIONS_KEY",
    ):
        assert key in sync_host
    build_runtime_env = sync_host[
        sync_host.index("build_runtime_env() {") : sync_host.index("sync_release_data() {")
    ]
    required_env = build_runtime_env.partition("local -a required_env=(")[2].partition(")")[0]
    assert "WEB_DATABASE_URL" not in required_env
    assert "sed -n 's/^WEB_DATABASE_URL=//p'" in build_runtime_env
    assert "retained web database credential is duplicated" in build_runtime_env
    assert "retained web database credential is empty" in build_runtime_env


def test_csv_sync_requires_the_committed_runtime_contract_before_publication() -> None:
    deploy = DEPLOY_SH.read_text()
    workflow = SYNC_DATA_WORKFLOW.read_text()
    sync_host = CSV_SYNC_HOST.read_text()

    assert "scripts/derive-crawler-runtime-contract.mjs" in workflow
    assert "scripts/verify-crawler-release-bridge.py" in workflow
    assert (
        "source: scripts/crawler-csv-sync-host.sh,"
        "scripts/verify-crawler-release-bridge.py" in workflow
    )
    assert "--kind data" in workflow
    assert "target_data_contract" in workflow
    assert "current_data_contract" in workflow
    assert "requested CSV snapshot is stale relative to current main" in workflow
    assert "current main CSV snapshot advanced before publication" in workflow
    assert "before_contract" in workflow
    assert "run_sync=false" in workflow
    assert "SYNC_RUNTIME_CONTRACT_SHA256" in workflow
    assert (
        "SYNC_RUNTIME_CONTRACT_SHA256: "
        "${{ steps.runtime_contract.outputs.runtime_contract_sha256 }}" in workflow
    )
    assert "current_runtime_contract" not in workflow
    assert "--check-runtime" in workflow
    assert 'if [[ "$status" -eq 75 ]]' in workflow
    assert workflow.index("--check-runtime") < workflow.index(
        "/usr/local/sbin/jobseek-maintenance window"
    )
    assert "JOBSEEK_RUNTIME_CONTRACT_SHA256" in deploy
    assert "JOBSEEK_RUNTIME_CONTRACT_SHA256" in sync_host
    assert ".crawler-active-release" in sync_host
    contract_gate = sync_host.index("verify_runtime_contract() {")
    credentials = sync_host.index("build_runtime_env() {")
    image = sync_host.index("CRAWLER_IMAGE_REF)")
    publication = sync_host.index("command_args=(go-typesense-exporter --sync-registry)")
    assert image < contract_gate < credentials < publication
    assert '"$ACTIVE_RELEASE/environment.env"' in sync_host
    assert '"$ACTIVE_RELEASE/success.env"' in sync_host
    assert "return 75" in sync_host
    main = sync_host[sync_host.index('USAGE="crawler-csv-sync-host.sh') :]
    actual_prepare = main.index('candidate_generation="$(')
    actual_noop = main.index(
        'if active_data_contract_matches "$DATA_CONTRACT_SHA256"', actual_prepare
    )
    runtime_gate = main.index('verify_runtime_contract "$RUNTIME_CONTRACT_SHA256"', actual_noop)
    assert actual_prepare < actual_noop < runtime_gate
    check_verification = main.index("verify_candidate_archive_contract")
    check_noop = main.index('if active_data_contract_matches "$DATA_CONTRACT_SHA256"')
    assert check_verification < check_noop
    assert "SYNC_DATA_CONTRACT_SHA256" in workflow
    assert "SYNC_ARCHIVE_SHA256" in workflow
    assert "/home/deploy/csv-candidates/" in workflow
    assert "/home/deploy/csv-overlay" not in workflow
    assert '"$ACTIVE_DATA_DIR:/app/data:ro"' in sync_host
    assert 'active_data_contract_matches "$DATA_CONTRACT_SHA256"' in sync_host


def test_csv_sync_runtime_contract_mismatch_is_retryable_but_corruption_is_fatal() -> None:
    sync_host = CSV_SYNC_HOST.read_text()
    verifier = sync_host[
        sync_host.index("load_committed_release() {") : sync_host.index(
            "\nactivate_release_generation() {"
        )
    ]
    assert "cmp -s \\\n    <(sed '/^COMPOSE_FILE=/d' \"$DEPLOY_ENV\")" in verifier
    assert '"$ACTIVE_RELEASE/environment.env" "$ACTIVE_RELEASE/success.env"' in verifier
    assert "committed crawler runtime contract is duplicated or invalid" in verifier
    assert "WAIT: CSV config requires a crawler runtime" in verifier
    assert "return 75" in verifier


def _create_v3_release(
    release_root: Path,
    name: str,
    runtime_contract: str,
    revision: str,
    board_value: str,
    *,
    web_database_url: str | None = None,
) -> tuple[Path, str]:
    release = release_root / name
    release.mkdir(parents=True)
    compose = release / "docker-compose.yml"
    environment = release / "environment.env"
    success = release / "success.env"
    compose.write_text("services: {}\n", encoding="utf-8")
    environment_lines = [
        "CRAWLER_IMAGE_REF=ghcr.io/colophon-group/jobseek-crawler@sha256:" + "b" * 64,
        f"JOBSEEK_RUNTIME_CONTRACT_SHA256={runtime_contract}",
        "LOCAL_DATABASE_URL=postgresql://local",
        "TYPESENSE_HOST=typesense",
        "TYPESENSE_PORT=8108",
        "TYPESENSE_PROTOCOL=http",
        "TYPESENSE_OPERATIONS_KEY=secret",
    ]
    if web_database_url is not None:
        environment_lines.append(f"WEB_DATABASE_URL={web_database_url}")
    environment.write_text("\n".join((*environment_lines, "")), encoding="utf-8")
    environment.chmod(0o600)
    success.write_text(f"JOBSEEK_RUNTIME_CONTRACT_SHA256={runtime_contract}\n", encoding="utf-8")
    data = release / "data"
    data.mkdir()
    board = data / "boards.csv"
    board.write_text(f"slug\n{board_value}\n", encoding="utf-8")
    board_digest = hashlib.sha256(board.read_bytes()).hexdigest()
    data_manifest = release / "data-files.sha256"
    data_manifest.write_text(f"{board_digest}  boards.csv\n", encoding="utf-8")
    data_contract = hashlib.sha256(data_manifest.read_bytes()).hexdigest()
    compose_digest = hashlib.sha256(compose.read_bytes()).hexdigest()
    environment_digest = hashlib.sha256(environment.read_bytes()).hexdigest()
    success_digest = hashlib.sha256(success.read_bytes()).hexdigest()
    (release / "docker-compose.sha256").write_text(f"{compose_digest}\n", encoding="utf-8")
    (release / "environment.sha256").write_text(f"{environment_digest}\n", encoding="utf-8")
    (release / "release.manifest").write_text(
        "\n".join(
            (
                "RELEASE_FORMAT_VERSION=3",
                f"COMPOSE_SHA256={compose_digest}",
                f"ENVIRONMENT_SHA256={environment_digest}",
                f"SUCCESS_SHA256={success_digest}",
                f"DATA_FILES_SHA256={hashlib.sha256(data_manifest.read_bytes()).hexdigest()}",
                f"DATA_CONTRACT_SHA256={data_contract}",
                f"DATA_REVISION={revision}",
                "HAS_IMAGE_OVERRIDE=0",
                "",
            )
        ),
        encoding="utf-8",
    )
    return release, data_contract


def _replace_release_manifest_value(release: Path, key: str, value: str | None) -> None:
    manifest = release / "release.manifest"
    lines = [
        line
        for line in manifest.read_text(encoding="utf-8").splitlines()
        if not line.startswith(f"{key}=")
    ]
    if value is not None:
        lines.append(f"{key}={value}")
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _refresh_release_snapshot_digests(release: Path) -> None:
    environment_digest = hashlib.sha256((release / "environment.env").read_bytes()).hexdigest()
    success_digest = hashlib.sha256((release / "success.env").read_bytes()).hexdigest()
    (release / "environment.sha256").write_text(f"{environment_digest}\n", encoding="utf-8")
    _replace_release_manifest_value(release, "ENVIRONMENT_SHA256", environment_digest)
    _replace_release_manifest_value(release, "SUCCESS_SHA256", success_digest)


def _create_full_deploy_v3_release(
    release_root: Path,
    name: str,
    marker: str,
) -> tuple[Path, dict[str, str]]:
    release = release_root / name
    release.mkdir(parents=True)
    revision = marker * 40
    runtime_contract = marker * 64
    crawler_ref = "ghcr.io/colophon-group/jobseek-crawler@sha256:" + marker * 64
    browser_ref = "ghcr.io/colophon-group/jobseek-crawler-browser@sha256:" + marker * 64
    shim_ref = "ghcr.io/colophon-group/jobseek-murmur-shim@sha256:" + marker * 64
    compose = release / "docker-compose.yml"
    compose.write_text(f"services:\n  worker-1:\n    image: {crawler_ref}\n", encoding="utf-8")
    identity_lines = (
        f"CRAWLER_IMAGE_TAG=v0.13.{int(marker, 16)}",
        f"CRAWLER_IMAGE_REF={crawler_ref}",
        f"BROWSER_IMAGE_REF={browser_ref}",
        f"SHIM_IMAGE_REF={shim_ref}",
        f"JOBSEEK_DEPLOY_REVISION={revision}",
        f"JOBSEEK_RUNTIME_CONTRACT_SHA256={runtime_contract}",
    )
    environment = release / "environment.env"
    environment.write_text(
        "\n".join((*identity_lines, f"WEB_DATABASE_URL=postgresql://web-{marker}", "")),
        encoding="utf-8",
    )
    environment.chmod(0o600)
    success = release / "success.env"
    success.write_text("\n".join((*identity_lines, "")), encoding="utf-8")
    data = release / "data"
    data.mkdir()
    board = data / "boards.csv"
    board.write_text(f"slug\n{marker.upper()}\n", encoding="utf-8")
    board_digest = hashlib.sha256(board.read_bytes()).hexdigest()
    data_manifest = release / "data-files.sha256"
    data_manifest.write_text(f"{board_digest}  boards.csv\n", encoding="utf-8")
    data_contract = hashlib.sha256(data_manifest.read_bytes()).hexdigest()
    compose_digest = hashlib.sha256(compose.read_bytes()).hexdigest()
    environment_digest = hashlib.sha256(environment.read_bytes()).hexdigest()
    success_digest = hashlib.sha256(success.read_bytes()).hexdigest()
    (release / "docker-compose.sha256").write_text(f"{compose_digest}\n", encoding="utf-8")
    (release / "environment.sha256").write_text(f"{environment_digest}\n", encoding="utf-8")
    (release / "release.manifest").write_text(
        "\n".join(
            (
                "RELEASE_FORMAT_VERSION=3",
                f"COMPOSE_SHA256={compose_digest}",
                f"ENVIRONMENT_SHA256={environment_digest}",
                f"SUCCESS_SHA256={success_digest}",
                f"DATA_FILES_SHA256={data_contract}",
                f"DATA_CONTRACT_SHA256={data_contract}",
                f"DATA_REVISION={revision}",
                "HAS_IMAGE_OVERRIDE=0",
                "",
            )
        ),
        encoding="utf-8",
    )
    return release, {
        "browser_ref": browser_ref,
        "crawler_ref": crawler_ref,
        "data_contract": data_contract,
        "revision": revision,
        "runtime_contract": runtime_contract,
        "shim_ref": shim_ref,
    }


def _create_legacy_format2_release(
    release_root: Path,
    name: str,
    marker: str,
    *,
    newline_terminated: bool = True,
) -> tuple[Path, dict[str, str]]:
    release = release_root / name
    release.mkdir(parents=True)
    source_revision = marker * 40
    runtime_contract = marker * 64
    crawler_ref = "ghcr.io/colophon-group/jobseek-crawler@sha256:" + marker * 64
    browser_ref = "ghcr.io/colophon-group/jobseek-crawler-browser@sha256:" + marker * 64
    shim_ref = "ghcr.io/colophon-group/jobseek-murmur-shim@sha256:" + marker * 64
    compose = release / "docker-compose.yml"
    compose.write_text(
        "\n".join(
            (
                "services:",
                f"  worker-1: {{image: {crawler_ref}}}",
                f"  browser-1: {{image: {browser_ref}}}",
                f"  murmur-shim: {{image: {shim_ref}}}",
                "",
            )
        ),
        encoding="utf-8",
    )
    identity_lines = (
        f"CRAWLER_IMAGE_TAG=v0.13.{int(marker, 16)}",
        f"CRAWLER_IMAGE_REF={crawler_ref}",
        f"BROWSER_IMAGE_REF={browser_ref}",
        f"SHIM_IMAGE_REF={shim_ref}",
        f"JOBSEEK_DEPLOY_REVISION={source_revision}",
    )
    ending = "\n" if newline_terminated else ""
    environment = release / "environment.env"
    environment.write_text(
        "\n".join(
            (
                *identity_lines,
                "LOCAL_DATABASE_URL=postgresql://local",
                "WEB_DATABASE_URL=postgresql://web",
                "TYPESENSE_HOST=typesense",
                "TYPESENSE_PORT=8108",
                "TYPESENSE_PROTOCOL=http",
                "TYPESENSE_OPERATIONS_KEY=secret",
            )
        )
        + ending,
        encoding="utf-8",
    )
    environment.chmod(0o600)
    success = release / "success.env"
    success.write_text("\n".join(identity_lines) + ending, encoding="utf-8")
    override = release / "rollback-images.override.yml"
    override.write_text(compose.read_text(encoding="utf-8"), encoding="utf-8")
    compose_digest = hashlib.sha256(compose.read_bytes()).hexdigest()
    environment_digest = hashlib.sha256(environment.read_bytes()).hexdigest()
    success_digest = hashlib.sha256(success.read_bytes()).hexdigest()
    override_digest = hashlib.sha256(override.read_bytes()).hexdigest()
    (release / "docker-compose.sha256").write_text(f"{compose_digest}\n", encoding="utf-8")
    (release / "environment.sha256").write_text(f"{environment_digest}\n", encoding="utf-8")
    (release / "release.manifest").write_text(
        "\n".join(
            (
                "RELEASE_FORMAT_VERSION=2",
                f"COMPOSE_SHA256={compose_digest}",
                f"ENVIRONMENT_SHA256={environment_digest}",
                f"SUCCESS_SHA256={success_digest}",
                f"IMAGE_OVERRIDE_SHA256={override_digest}",
                "BOOTSTRAP_LEGACY=1",
                "",
            )
        ),
        encoding="utf-8",
    )
    return release, {
        "browser_ref": browser_ref,
        "crawler_ref": crawler_ref,
        "runtime_contract": runtime_contract,
        "shim_ref": shim_ref,
        "source_revision": source_revision,
    }


def _create_legacy_format1_release(
    release_root: Path,
    name: str,
    marker: str,
) -> tuple[Path, dict[str, str]]:
    release, identity = _create_legacy_format2_release(release_root, name, marker)
    (release / "rollback-images.override.yml").unlink()
    manifest = release / "release.manifest"
    lines = [
        line
        for line in manifest.read_text(encoding="utf-8").splitlines()
        if not line.startswith(("IMAGE_OVERRIDE_SHA256=", "BOOTSTRAP_LEGACY="))
    ]
    lines[0] = "RELEASE_FORMAT_VERSION=1"
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return release, identity


def _install_csv_host_docker(binary_dir: Path) -> None:
    _write_executable(
        binary_dir / "docker",
        "#!/usr/bin/env python3\n"
        "from pathlib import Path\n"
        "import os, sys\n"
        "args = sys.argv[1:]\n"
        "if args[:1] == ['ps'] and '--no-trunc' in args:\n"
        "    print('a' * 64 + ' browser-1'); sys.exit(0)\n"
        "if args[:2] == ['image', 'inspect']:\n"
        "    assert args[-1].startswith('ghcr.io/colophon-group/jobseek-crawler@sha256:')\n"
        "    print('v1' if 'native-maintenance' in args[3] else '')\n"
        "elif args[:1] == ['compose'] and 'config' in args and '--images' in args:\n"
        "    env_file = Path(args[args.index('--env-file') + 1])\n"
        "    values = {}\n"
        "    for line in env_file.read_text().splitlines():\n"
        "        if '=' in line: values.setdefault(*line.split('=', 1))\n"
        "    for key in ('CRAWLER_IMAGE_REF', 'BROWSER_IMAGE_REF', 'SHIM_IMAGE_REF'):\n"
        "        if not (Path(__file__).parent / f'omit-{key}').exists(): print(values[key])\n"
        "elif args[:1] == ['run'] and '--check-board-disables' in args:\n"
        "    mounts = [args[i + 1] for i, item in enumerate(args[:-1]) if item == '-v']\n"
        "    data = [item for item in mounts if item.split(':')[1:] == ['/app/data', 'ro']]\n"
        "    if len(data) != 1 or not Path(data[0].split(':')[0]).is_dir():\n"
        "        print('installed crawler sync requires /app/data to be a separate '\n"
        "              'read-only mount', file=sys.stderr)\n"
        "        sys.exit(1)\n"
        "    check_log = os.environ.get('TEST_CSV_CHECK_ARGS_LOG')\n"
        "    order_log = os.environ.get('TEST_CSV_RUN_ORDER_LOG')\n"
        "    if check_log: Path(check_log).write_text('\\n'.join(args) + '\\n')\n"
        "    env_log = os.environ.get('TEST_CSV_CHECK_ENV_LOG')\n"
        "    if env_log: Path(env_log).write_text(os.environ.get('LOCAL_DATABASE_URL', ''))\n"
        "    if order_log:\n"
        "        with open(order_log, 'a') as handle: handle.write('check\\n')\n"
        "    sys.exit(int(os.environ.get('TEST_CSV_CHECK_EXIT', '0')))\n"
        "elif args[:1] == ['run']:\n"
        "    order_log = os.environ.get('TEST_CSV_RUN_ORDER_LOG')\n"
        "    if order_log:\n"
        "        with open(order_log, 'a') as handle: handle.write('sync\\n')\n"
        "    log = os.environ.get('TEST_CSV_SYNC_LOG')\n"
        "    env_log = os.environ.get('TEST_CSV_SYNC_ENV_LOG')\n"
        "    args_log = os.environ.get('TEST_CSV_SYNC_ARGS_LOG')\n"
        "    runs_log = os.environ.get('TEST_CSV_SYNC_RUNS_LOG')\n"
        "    volume = next((item for item in args if item.endswith(':/app/data:ro')), '')\n"
        "    data = volume.split(':', 1)[0]\n"
        "    role = next(item for item in args if item.startswith('CRAWLER_DB_ROLE='))\n"
        "    role = role.split('=', 1)[1]\n"
        "    if args_log: Path(args_log).write_text('\\n'.join(args) + '\\n')\n"
        "    if log:\n"
        "        Path(log).write_text(data + '\\n')\n"
        "    if runs_log:\n"
        "        with open(runs_log, 'a') as runs: runs.write(f'{role} {data}\\n')\n"
        "    if env_log:\n"
        "        env_file = Path(args[args.index('--env-file') + 1])\n"
        "        Path(env_log).write_text(env_file.read_text())\n"
        "    if role in os.environ.get('TEST_CSV_SYNC_FAIL_ROLES', '').split(','):\n"
        "        loosen = os.environ.get('TEST_CSV_SYNC_LOOSEN_ON_FAILURE')\n"
        "        if loosen: os.chmod(loosen, 0o640)\n"
        "        sys.exit(1)\n"
        "elif args[:2] == ['rm', '-f']:\n"
        "    sys.exit(int(os.environ.get('TEST_CSV_REMOVE_EXIT', '0')))\n"
        "else:\n"
        "    raise AssertionError(args)\n",
    )


def _csv_host_test_environment(
    tmp_path: Path,
    release_root: Path,
    active: Path,
    live_env: Path,
    candidates: Path,
) -> dict[str, str]:
    binaries = tmp_path / "bin"
    binaries.mkdir(exist_ok=True)
    _write_executable(
        binaries / "stat",
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "print(oct(os.stat(sys.argv[-1]).st_mode & 0o777)[2:])\n",
    )
    _write_executable(
        binaries / "sha256sum",
        "#!/usr/bin/env python3\n"
        "import hashlib, pathlib, sys\n"
        "path = pathlib.Path(sys.argv[-1])\n"
        "if sys.argv[1:] == ['--strict', '--status', '-c', 'crawler-deploy-tools.sha256']:\n"
        "    for line in path.read_text().splitlines():\n"
        "        digest, name = line.split('  ')\n"
        "        if hashlib.sha256(pathlib.Path(name).read_bytes()).hexdigest() != digest:\n"
        "            sys.exit(1)\n"
        "else:\n"
        "    print(f'{hashlib.sha256(path.read_bytes()).hexdigest()}  {path}')\n",
    )
    return {
        **os.environ,
        "PATH": f"{binaries}:{os.environ['PATH']}",
        "JOBSEEK_DEPLOY_DIR": str(tmp_path),
        "JOBSEEK_DEPLOY_ENV": str(live_env),
        "JOBSEEK_ACTIVE_RELEASE_POINTER": str(active),
        "JOBSEEK_ACTIVE_RELEASE_ROOT": str(release_root),
        "JOBSEEK_PUBLICATION_JOURNAL": str(tmp_path / "journal"),
        "JOBSEEK_CANDIDATE_ROOT": str(candidates),
        "JOBSEEK_RUNTIME_ENV_ROOT": str(tmp_path),
    }


def _create_csv_candidate(
    candidate_root: Path,
    revision: str,
    run_id: int,
    attempt: int,
    files: dict[str, bytes],
    runtime_contract: str | None = None,
    compatible_revisions: list[str] | None = None,
) -> tuple[str, str, str]:
    candidate_id = f"{revision}-{run_id}-{attempt}"
    candidate = candidate_root / candidate_id
    payload = candidate / "payload"
    data = payload / "data"
    data.mkdir(parents=True)
    rows = []
    for relative, content in sorted(files.items()):
        path = data / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        rows.append((relative, hashlib.sha256(content).hexdigest()))
    manifest = payload / "data-files.sha256"
    manifest.write_text(
        "".join(f"{digest}  {relative}\n" for relative, digest in rows),
        encoding="utf-8",
    )
    attestation = None
    if runtime_contract is not None:
        revisions = compatible_revisions or [revision]
        attestation = payload / "runtime-attestation.env"
        attestation.write_text(
            "".join(
                (
                    "RUNTIME_ATTESTATION_FORMAT_VERSION=1\n",
                    f"PREVIOUS_REVISION={revision}\n",
                    f"RUNTIME_CONTRACT_SHA256={runtime_contract}\n",
                    *(f"COMPATIBLE_REVISION={item}\n" for item in revisions),
                )
            ),
            encoding="utf-8",
        )
    archive = candidate / "csv-snapshot.tar"
    with tarfile.open(archive, "w") as bundle:
        bundle.add(data, arcname="data")
        bundle.add(manifest, arcname="data-files.sha256")
        if attestation is not None:
            bundle.add(attestation, arcname="runtime-attestation.env")
    data_contract = hashlib.sha256(manifest.read_bytes()).hexdigest()
    archive_sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    shutil.rmtree(payload)
    return candidate_id, data_contract, archive_sha


def test_legacy_format2_bootstrap_attests_old_runtime_and_is_idempotent(
    tmp_path: Path,
) -> None:
    release_root = tmp_path / "releases"
    candidates = tmp_path / "candidates"
    candidates.mkdir()
    legacy, identity = _create_legacy_format2_release(release_root, "legacy.production", "b")
    previous_revision = "c" * 40
    active = tmp_path / ".crawler-active-release"
    active.symlink_to(legacy)
    live_env = tmp_path / ".env"
    shutil.copyfile(legacy / "environment.env", live_env)
    live_env.chmod(0o600)
    env = _csv_host_test_environment(tmp_path, release_root, active, live_env, candidates)
    _install_csv_host_docker(tmp_path / "bin")
    env["TEST_CSV_SYNC_LOG"] = str(tmp_path / "sync.log")
    env["TEST_CSV_SYNC_ENV_LOG"] = str(tmp_path / "sync-env.log")
    env["TEST_CSV_SYNC_ARGS_LOG"] = str(tmp_path / "sync-args.log")
    candidate_id, data_contract, archive_sha = _create_csv_candidate(
        candidates,
        previous_revision,
        71,
        1,
        {"boards.csv": b"slug\nB\n"},
        identity["runtime_contract"],
        [previous_revision, identity["source_revision"]],
    )
    bash = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").exists() else "bash"
    command = [
        bash,
        str(CSV_SYNC_HOST),
        "--bootstrap-current",
        previous_revision,
        identity["runtime_contract"],
        data_contract,
        candidate_id,
        archive_sha,
    ]
    first = subprocess.run(command, check=False, capture_output=True, text=True, env=env)
    assert first.returncode == 0, first.stderr
    bridged = active.resolve()
    assert bridged != legacy.resolve()
    assert (
        (bridged / "release.manifest")
        .read_text(encoding="utf-8")
        .startswith("RELEASE_FORMAT_VERSION=3\n")
    )
    for evidence in (bridged / "environment.env", bridged / "success.env"):
        assert (
            evidence.read_text(encoding="utf-8").count(
                f"JOBSEEK_RUNTIME_CONTRACT_SHA256={identity['runtime_contract']}\n"
            )
            == 1
        )
    bridge_manifest = (bridged / "release.manifest").read_text(encoding="utf-8")
    assert "LEGACY_BRIDGE_FORMAT_VERSION=1\n" in bridge_manifest
    assert f"LEGACY_SOURCE_REVISION={identity['source_revision']}\n" in bridge_manifest
    assert f"LEGACY_SOURCE_CRAWLER_IMAGE_REF={identity['crawler_ref']}\n" in bridge_manifest
    assert (bridged / "data" / "boards.csv").read_bytes() == b"slug\nB\n"
    assert Path(env["TEST_CSV_SYNC_LOG"]).read_text(encoding="utf-8").strip() == str(
        bridged / "data"
    )
    sync_environment = Path(env["TEST_CSV_SYNC_ENV_LOG"]).read_text(encoding="utf-8")
    assert "WEB_DATABASE_URL=" not in sync_environment
    assert "postgresql://web" not in first.stdout
    assert "postgresql://web" not in first.stderr
    assert Path(env["TEST_CSV_SYNC_ARGS_LOG"]).read_text().splitlines()[-2:] == [
        "go-typesense-exporter",
        "--sync-registry",
    ]
    assert not (candidates / candidate_id).exists()

    # A workflow retry re-copies the same immutable archive. Once the bridge
    # is active, bootstrap is an exact no-op and consumes the duplicate.
    repeated_id, repeated_contract, repeated_archive = _create_csv_candidate(
        candidates,
        previous_revision,
        71,
        1,
        {"boards.csv": b"slug\nB\n"},
        identity["runtime_contract"],
        [previous_revision, identity["source_revision"]],
    )
    assert (repeated_id, repeated_contract) == (candidate_id, data_contract)
    command[7] = repeated_archive
    retry = subprocess.run(command, check=False, capture_output=True, text=True, env=env)
    assert retry.returncode == 0, retry.stderr
    assert active.resolve() == bridged
    assert not (candidates / candidate_id).exists()


@pytest.mark.parametrize("action", ["restore-previous", "promote-target"])
def test_interrupted_csv_publication_scopes_retained_web_credential_to_recovery(
    tmp_path: Path,
    action: str,
) -> None:
    release_root = tmp_path / "releases"
    candidates = tmp_path / "candidates"
    candidates.mkdir()
    runtime_contract = "1" * 64
    credential = "postgresql://legacy-recovery-only"
    previous, _ = _create_v3_release(
        release_root,
        "release-previous.legacy",
        runtime_contract,
        "a" * 40,
        "previous",
        web_database_url=credential if action == "restore-previous" else None,
    )
    target, _ = _create_v3_release(
        release_root,
        "release-target.legacy",
        runtime_contract,
        "b" * 40,
        "target",
        web_database_url=credential if action == "promote-target" else None,
    )
    active = tmp_path / ".crawler-active-release"
    active.symlink_to(previous)
    live_env = tmp_path / ".env"
    shutil.copyfile(previous / "environment.env", live_env)
    live_env.chmod(0o600)
    journal = tmp_path / "journal"
    journal.write_text(
        "\n".join(
            (
                "PUBLICATION_FORMAT_VERSION=1",
                "SYNC_SUCCEEDED=0",
                f"RECOVERY_ACTION={action}",
                f"PREVIOUS_RELEASE={previous}",
                f"TARGET_RELEASE={target}",
                "",
            )
        ),
        encoding="utf-8",
    )
    journal.chmod(0o600)
    env = _csv_host_test_environment(tmp_path, release_root, active, live_env, candidates)
    _install_csv_host_docker(tmp_path / "bin")
    sync_environment_log = tmp_path / "sync-environment.log"
    env["TEST_CSV_SYNC_ENV_LOG"] = str(sync_environment_log)
    bash = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").exists() else "bash"
    result = subprocess.run(
        [bash, str(CSV_SYNC_HOST), "--recover-only"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert not journal.exists()
    assert active.resolve() == (target if action == "promote-target" else previous)
    sync_environment = sync_environment_log.read_text(encoding="utf-8")
    assert "WEB_DATABASE_URL=" not in sync_environment
    assert credential not in result.stdout
    assert credential not in result.stderr


@pytest.mark.parametrize(
    ("web_database_lines", "expected_error"),
    [
        (
            "WEB_DATABASE_URL=postgresql://one\nWEB_DATABASE_URL=postgresql://two\n",
            "retained web database credential is duplicated",
        ),
        ("WEB_DATABASE_URL=\n", "retained web database credential is empty"),
    ],
)
def test_csv_recovery_rejects_malformed_retained_web_credential(
    tmp_path: Path,
    web_database_lines: str,
    expected_error: str,
) -> None:
    release_root = tmp_path / "releases"
    candidates = tmp_path / "candidates"
    candidates.mkdir()
    runtime_contract = "1" * 64
    previous, _ = _create_v3_release(
        release_root, "release-previous.malformed", runtime_contract, "a" * 40, "previous"
    )
    target, _ = _create_v3_release(
        release_root, "release-target.current", runtime_contract, "b" * 40, "target"
    )
    environment = previous / "environment.env"
    environment.write_text(
        environment.read_text(encoding="utf-8") + web_database_lines,
        encoding="utf-8",
    )
    _refresh_release_snapshot_digests(previous)
    active = tmp_path / ".crawler-active-release"
    active.symlink_to(previous)
    live_env = tmp_path / ".env"
    shutil.copyfile(environment, live_env)
    live_env.chmod(0o600)
    journal = tmp_path / "journal"
    journal.write_text(
        "\n".join(
            (
                "PUBLICATION_FORMAT_VERSION=1",
                "SYNC_SUCCEEDED=0",
                "RECOVERY_ACTION=restore-previous",
                f"PREVIOUS_RELEASE={previous}",
                f"TARGET_RELEASE={target}",
                "",
            )
        ),
        encoding="utf-8",
    )
    journal.chmod(0o600)
    env = _csv_host_test_environment(tmp_path, release_root, active, live_env, candidates)
    _install_csv_host_docker(tmp_path / "bin")
    sync_environment_log = tmp_path / "sync-environment.log"
    env["TEST_CSV_SYNC_ENV_LOG"] = str(sync_environment_log)
    bash = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").exists() else "bash"
    result = subprocess.run(
        [bash, str(CSV_SYNC_HOST), "--recover-only"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode != 0
    assert journal.exists()
    assert not sync_environment_log.exists()
    assert expected_error in result.stderr
    assert "postgresql://one" not in result.stderr
    assert "postgresql://two" not in result.stderr


def _run_failed_csv_publication(
    tmp_path: Path, fail_roles: str, *, loosen_previous: bool = False
) -> tuple[subprocess.CompletedProcess[str], list[str], Path, Path, Path]:
    release_root = tmp_path / "releases"
    candidates = tmp_path / "candidates"
    candidates.mkdir()
    runtime_contract = "1" * 64
    previous, _ = _create_v3_release(
        release_root, "release-previous", runtime_contract, "a" * 40, "previous"
    )
    active = tmp_path / ".crawler-active-release"
    active.symlink_to(previous)
    live_env = tmp_path / ".env"
    shutil.copyfile(previous / "environment.env", live_env)
    live_env.chmod(0o600)
    revision = "b" * 40
    candidate_id, data_contract, archive_sha = _create_csv_candidate(
        candidates, revision, 91, 1, {"boards.csv": b"slug\ntarget\n"}
    )
    env = _csv_host_test_environment(tmp_path, release_root, active, live_env, candidates)
    _install_csv_host_docker(tmp_path / "bin")
    runs_log = tmp_path / "sync-runs.log"
    env["TEST_CSV_SYNC_RUNS_LOG"] = str(runs_log)
    env["TEST_CSV_SYNC_FAIL_ROLES"] = fail_roles
    # The container of a failed run is already gone, so removing it fails too.
    env["TEST_CSV_REMOVE_EXIT"] = "1"
    if loosen_previous:
        env["TEST_CSV_SYNC_LOOSEN_ON_FAILURE"] = str(previous / "environment.env")
    bash = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").exists() else "bash"
    result = subprocess.run(
        [
            bash,
            str(CSV_SYNC_HOST),
            revision,
            runtime_contract,
            data_contract,
            candidate_id,
            archive_sha,
        ],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    runs = runs_log.read_text(encoding="utf-8").splitlines() if runs_log.exists() else []
    return result, runs, active, previous, tmp_path / "journal"


def test_failed_csv_publication_recovery_restores_previous_data(tmp_path: Path) -> None:
    result, runs, active, previous, journal = _run_failed_csv_publication(tmp_path, "csv-sync")

    assert result.returncode != 0
    assert "requires recovery before later mutation" not in result.stderr
    assert runs[1:] == [f"recovery-sync {previous / 'data'}"]
    assert not journal.exists()
    assert active.resolve() == previous


def test_failed_csv_publication_recovery_keeps_journal(tmp_path: Path) -> None:
    result, runs, active, previous, journal = _run_failed_csv_publication(
        tmp_path, "csv-sync,recovery-sync"
    )

    assert result.returncode != 0
    assert "requires recovery before later mutation" in result.stderr
    assert runs[1:] == [f"recovery-sync {previous / 'data'}"]
    assert journal.exists()
    assert active.resolve() == previous
    assert list(tmp_path.glob("jobseek-csv-sync-env.*")) == []


def test_failed_csv_publication_recovery_never_mounts_target_data(tmp_path: Path) -> None:
    result, runs, active, previous, journal = _run_failed_csv_publication(
        tmp_path, "csv-sync", loosen_previous=True
    )

    assert result.returncode != 0
    assert "committed crawler environment permissions are unsafe" in result.stderr
    assert "requires recovery before later mutation" in result.stderr
    assert [run.split(" ", 1)[0] for run in runs] == ["csv-sync"]
    assert journal.exists()
    assert active.resolve() == previous


def test_failed_bootstrap_recovery_never_promotes_unsynced_target(tmp_path: Path) -> None:
    release_root = tmp_path / "releases"
    candidates = tmp_path / "candidates"
    candidates.mkdir()
    legacy, identity = _create_legacy_format2_release(release_root, "legacy.production", "b")
    previous_revision = "c" * 40
    active = tmp_path / ".crawler-active-release"
    active.symlink_to(legacy)
    live_env = tmp_path / ".env"
    shutil.copyfile(legacy / "environment.env", live_env)
    live_env.chmod(0o600)
    env = _csv_host_test_environment(tmp_path, release_root, active, live_env, candidates)
    _install_csv_host_docker(tmp_path / "bin")
    runs_log = tmp_path / "sync-runs.log"
    env["TEST_CSV_SYNC_RUNS_LOG"] = str(runs_log)
    env["TEST_CSV_SYNC_FAIL_ROLES"] = "bootstrap-sync,recovery-sync"
    candidate_id, data_contract, archive_sha = _create_csv_candidate(
        candidates,
        previous_revision,
        92,
        1,
        {"boards.csv": b"slug\nB\n"},
        identity["runtime_contract"],
        [previous_revision, identity["source_revision"]],
    )
    bash = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").exists() else "bash"
    result = subprocess.run(
        [
            bash,
            str(CSV_SYNC_HOST),
            "--bootstrap-current",
            previous_revision,
            identity["runtime_contract"],
            data_contract,
            candidate_id,
            archive_sha,
        ],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode != 0
    assert "requires recovery before later mutation" in result.stderr
    runs = runs_log.read_text(encoding="utf-8").splitlines()
    assert [run.split(" ", 1)[0] for run in runs] == ["bootstrap-sync", "recovery-sync"]
    assert active.resolve() == legacy.resolve()
    journal = tmp_path / "journal"
    assert journal.exists()
    assert "SYNC_SUCCEEDED=0\n" in journal.read_text(encoding="utf-8")


def test_current_csv_sync_runtime_environment_omits_web_credential(tmp_path: Path) -> None:
    release_root = tmp_path / "releases"
    candidates = tmp_path / "candidates"
    candidates.mkdir()
    runtime_contract = "1" * 64
    current, _ = _create_v3_release(
        release_root, "release-current", runtime_contract, "a" * 40, "current"
    )
    active = tmp_path / ".crawler-active-release"
    active.symlink_to(current)
    live_env = tmp_path / ".env"
    shutil.copyfile(current / "environment.env", live_env)
    live_env.chmod(0o600)
    revision = "b" * 40
    candidate_id, data_contract, archive_sha = _create_csv_candidate(
        candidates, revision, 81, 1, {"boards.csv": b"slug\nnext\n"}
    )
    env = _csv_host_test_environment(tmp_path, release_root, active, live_env, candidates)
    _install_csv_host_docker(tmp_path / "bin")
    sync_environment_log = tmp_path / "sync-environment.log"
    env["TEST_CSV_SYNC_ENV_LOG"] = str(sync_environment_log)
    args_log = tmp_path / "sync-args.log"
    env["TEST_CSV_SYNC_ARGS_LOG"] = str(args_log)
    bash = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").exists() else "bash"
    result = subprocess.run(
        [
            bash,
            str(CSV_SYNC_HOST),
            revision,
            runtime_contract,
            data_contract,
            candidate_id,
            archive_sha,
        ],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert "WEB_DATABASE_URL=" not in sync_environment_log.read_text(encoding="utf-8")
    arguments = args_log.read_text().splitlines()
    assert arguments[-2:] == ["go-typesense-exporter", "--sync-registry"]
    assert "uv" not in arguments
    assert "--env-file" in arguments
    assert f"{active.resolve() / 'data'}:/app/data:ro" in arguments


def _csv_board_check_case(tmp_path: Path) -> tuple[list[str], dict[str, str], Path, Path, Path]:
    release_root = tmp_path / "releases"
    candidates = tmp_path / "candidates"
    candidates.mkdir()
    runtime_contract = "1" * 64
    current, _ = _create_v3_release(
        release_root, "release-current", runtime_contract, "a" * 40, "current"
    )
    active = tmp_path / ".crawler-active-release"
    active.symlink_to(current)
    live_env = tmp_path / ".env"
    shutil.copyfile(current / "environment.env", live_env)
    live_env.chmod(0o600)
    revision = "b" * 40
    candidate_id, data_contract, archive_sha = _create_csv_candidate(
        candidates, revision, 91, 1, {"boards.csv": b"slug\nnext\n"}
    )
    env = _csv_host_test_environment(tmp_path, release_root, active, live_env, candidates)
    _install_csv_host_docker(tmp_path / "bin")
    env["TEST_CSV_CHECK_ARGS_LOG"] = str(tmp_path / "check-args.log")
    env["TEST_CSV_SYNC_ARGS_LOG"] = str(tmp_path / "sync-args.log")
    env["TEST_CSV_RUN_ORDER_LOG"] = str(tmp_path / "run-order.log")
    bash = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").exists() else "bash"
    command = [
        bash,
        str(CSV_SYNC_HOST),
        revision,
        runtime_contract,
        data_contract,
        candidate_id,
        archive_sha,
    ]
    return command, env, release_root, current, active


def test_csv_publication_board_disable_refusal_writes_no_journal(tmp_path: Path) -> None:
    command, env, release_root, current, active = _csv_board_check_case(tmp_path)
    env["TEST_CSV_CHECK_EXIT"] = "65"
    env["TEST_CSV_CHECK_ENV_LOG"] = str(tmp_path / "check-env.log")

    result = subprocess.run(command, check=False, capture_output=True, text=True, env=env)

    assert result.returncode == 65, result.stderr
    assert "CSV publication refused before any write" in result.stderr
    assert not (tmp_path / "journal").exists()
    assert active.resolve() == current.resolve()
    assert list(release_root.glob("data-*")) == []
    assert not (tmp_path / "sync-args.log").exists()
    assert (tmp_path / "run-order.log").read_text().splitlines() == ["check"]
    arguments = (tmp_path / "check-args.log").read_text().splitlines()
    assert "--env-file" not in arguments
    assert [arguments[i + 1] for i, item in enumerate(arguments) if item == "-e"] == [
        "LOCAL_DATABASE_URL",
        "CRAWLER_DB_ROLE=csv-sync-check",
    ]
    database_url = (tmp_path / "check-env.log").read_text()
    assert database_url
    assert f"LOCAL_DATABASE_URL={database_url}\n" in (current / "environment.env").read_text()
    assert database_url not in "\n".join(arguments)
    image = arguments[arguments.index("go-typesense-exporter") - 1]
    assert f"CRAWLER_IMAGE_REF={image}\n" in (current / "environment.env").read_text()
    assert arguments[arguments.index("go-typesense-exporter") :] == [
        "go-typesense-exporter",
        "--sync-registry",
        "--check-board-disables",
        "--refusal-dispatch",
        "gh workflow run sync-data.yml -R colophon-group/jobseek -f revision=" + "b" * 40,
    ]
    mounts = [item for item in arguments if item.endswith(":/app/data:ro")]
    assert len(mounts) == 1
    assert Path(mounts[0].split(":", 1)[0]).parent.parent == release_root
    assert Path(mounts[0].split(":", 1)[0]).parent.name.startswith("data-" + "b" * 40)


def test_csv_publication_board_disable_check_failure_fails_closed(tmp_path: Path) -> None:
    # An image without the check rejects the flag with a usage error.
    command, env, release_root, current, active = _csv_board_check_case(tmp_path)
    env["TEST_CSV_CHECK_EXIT"] = "1"

    result = subprocess.run(command, check=False, capture_output=True, text=True, env=env)

    assert result.returncode == 1
    assert not (tmp_path / "journal").exists()
    assert active.resolve() == current.resolve()
    assert list(release_root.glob("data-*")) == []
    assert not (tmp_path / "sync-args.log").exists()


def test_csv_publication_passes_allowance_to_board_disable_check(tmp_path: Path) -> None:
    command, env, _, current, active = _csv_board_check_case(tmp_path)
    env["SYNC_ALLOW_BOARD_DISABLES"] = "120"

    result = subprocess.run(command, check=False, capture_output=True, text=True, env=env)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "run-order.log").read_text().splitlines() == ["check", "sync"]
    assert (tmp_path / "check-args.log").read_text().splitlines()[-2:] == [
        "--allow-board-disables",
        "120",
    ]
    assert "--allow-board-disables" not in (tmp_path / "sync-args.log").read_text()
    assert active.resolve() != current.resolve()
    assert not (tmp_path / "journal").exists()


@pytest.mark.parametrize("allowance", ["-1", "1e3", "01", "1234567", " 5"])
def test_csv_publication_rejects_invalid_allowance_before_mutation(
    tmp_path: Path, allowance: str
) -> None:
    command, env, release_root, current, active = _csv_board_check_case(tmp_path)
    env["SYNC_ALLOW_BOARD_DISABLES"] = allowance

    result = subprocess.run(command, check=False, capture_output=True, text=True, env=env)

    assert result.returncode == 1
    assert "SYNC_ALLOW_BOARD_DISABLES must be a non-negative whole number" in result.stderr
    assert not (tmp_path / "run-order.log").exists()
    assert active.resolve() == current.resolve()
    assert list(release_root.glob("data-*")) == []


def test_csv_board_disable_check_runs_under_lock_before_journal() -> None:
    sync_host = CSV_SYNC_HOST.read_text()
    main_flow = sync_host[
        sync_host.index('\nload_committed_release\nprune_publications "$CANDIDATE_ID"') :
    ]

    runtime = main_flow.index('verify_runtime_contract "$RUNTIME_CONTRACT_SHA256"')
    check = main_flow.index('check_board_disables "$candidate_generation" || board_check_status=$?')
    previous = main_flow.index('previous_release="$ACTIVE_RELEASE"')
    journal = main_flow.index("write_journal 0")
    sync = main_flow.index("sync_release_data")
    assert runtime < check < previous < journal < sync

    function = sync_host[
        sync_host.index("check_board_disables() {") : sync_host.index("write_journal() {")
    ]
    assert "build_runtime_env" not in function
    assert '"$ACTIVE_IMAGE_REF"' in function
    assert '-v "$generation/data:/app/data:ro"' in function


def test_board_disable_allowance_inputs_reach_both_publication_paths() -> None:
    sync_workflow = yaml.safe_load(SYNC_DATA_WORKFLOW.read_text())
    sync_inputs = sync_workflow[True]["workflow_dispatch"]["inputs"]
    assert sync_inputs["allow_board_disables"]["type"] == "string"
    sync_job = sync_workflow["jobs"]["sync"]
    assert sync_job["env"]["SYNC_ALLOW_BOARD_DISABLES"] == "${{ inputs.allow_board_disables }}"
    validation = next(
        step for step in sync_job["steps"] if step.get("name") == "Validate requested data snapshot"
    )
    assert "allow_board_disables must be a non-negative whole number" in validation["run"]
    ssh = next(step for step in sync_job["steps"] if step.get("name") == "Run sync via SSH")
    assert "SYNC_ALLOW_BOARD_DISABLES" in ssh["with"]["envs"].split(",")

    deploy_workflow = yaml.safe_load(DEPLOY_WORKFLOW.read_text())
    deploy_inputs = deploy_workflow[True]["workflow_dispatch"]["inputs"]
    assert deploy_inputs["allow_board_disables"]["type"] == "string"
    preflight = deploy_workflow["jobs"]["preflight"]["steps"]
    validation = next(
        step for step in preflight if step.get("name") == "Validate board-disable allowance"
    )
    assert validation["env"]["ALLOW_BOARD_DISABLES"] == "${{ inputs.allow_board_disables }}"
    deploy_step = next(
        step
        for step in deploy_workflow["jobs"]["deploy"]["steps"]
        if step.get("name") == "Deploy via SSH"
    )
    assert "JOBSEEK_ALLOW_BOARD_DISABLES" in deploy_step["with"]["envs"].split(",")
    assert (
        deploy_step["env"]["JOBSEEK_ALLOW_BOARD_DISABLES"] == "${{ inputs.allow_board_disables }}"
    )
    for value, valid in (
        ("", True),
        ("0", True),
        ("85", True),
        ("-1", False),
        ("01", False),
        ("x", False),
    ):
        result = subprocess.run(
            ["bash", "-c", validation["run"]],
            env={**os.environ, "ALLOW_BOARD_DISABLES": value},
            capture_output=True,
            check=False,
        )
        assert (result.returncode == 0) is valid, value
    pattern = "=~ ^(0|[1-9][0-9]{0,5})$ ]]"
    sync_validation = next(
        step for step in sync_job["steps"] if step.get("name") == "Validate requested data snapshot"
    )
    for text in (sync_validation["run"], CSV_SYNC_HOST.read_text(), DEPLOY_SH.read_text()):
        assert pattern in text


def test_deploy_board_disable_check_precedes_arm_recovery_quiescence_and_migration() -> None:
    script = DEPLOY_SH.read_text()

    initialize = script.index("\ninitialize_ghcr_docker_config\n")
    headroom = script.index("\nensure_deploy_disk_headroom\n")
    pull = script.index('\ndocker pull --quiet "$CRAWLER_IMAGE_REF" >/dev/null\n')
    prepare = script.index("\nprepare_forward_data_snapshot\n")
    check = script.index("\ncheck_forward_board_disables\n")
    snapshot = script.index("\nverify_active_deploy_snapshot\n")
    arm = script.index("\narm_deploy_rollback\n")
    recover = script.index('crawler-csv-sync-host.sh" --recover-only')
    bootstrap = script.index("\n  --bootstrap-current \\")
    maintenance = script.index("\nstart_maintenance_window\n")
    quiesce = script.index("\nstop_crawler_services 60")
    migrate = script.index("  --migrate-local\n")
    forward_sync = script.index("\nFORWARD_SYNC_STARTED=1\n")
    assert (
        initialize
        < headroom
        < pull
        < prepare
        < check
        < snapshot
        < arm
        < recover
        < bootstrap
        < maintenance
        < quiesce
        < migrate
        < forward_sync
    )
    assert script.count("\nensure_deploy_disk_headroom\n") == 1
    assert script.count("\nprepare_forward_data_snapshot\n") == 1
    assert script.count("\ncheck_forward_board_disables\n") == 1


@pytest.mark.parametrize(
    ("allowance", "expected_tail"),
    [
        (
            "",
            [
                "--refusal-dispatch",
                "gh workflow run deploy-crawler-browser.yml -R colophon-group/jobseek --ref main",
            ],
        ),
        (
            "400",
            [
                "--refusal-dispatch",
                "gh workflow run deploy-crawler-browser.yml -R colophon-group/jobseek --ref main",
                "--allow-board-disables",
                "400",
            ],
        ),
    ],
)
def test_deploy_board_disable_check_mounts_forward_data_snapshot_read_only(
    tmp_path: Path, allowance: str, expected_tail: list[str]
) -> None:
    script = DEPLOY_SH.read_text()
    function = script[
        script.index("check_forward_board_disables() {") : script.index(
            "verify_compose_service_image() {"
        )
    ]
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    args_log = tmp_path / "docker-args.log"
    _write_executable(
        binary_dir / "docker",
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" >"{args_log}"\nexit "${{DOCKER_EXIT:-0}}"\n',
    )
    snapshot = tmp_path / "forward" / "data"
    snapshot.mkdir(parents=True)
    harness = "\n".join(
        (
            "set -euo pipefail",
            'FORWARD_DATA_SNAPSHOT="$TEST_FORWARD_DATA_SNAPSHOT"',
            "OWNER=colophon-group",
            'CRAWLER_IMAGE_REF="ghcr.io/colophon-group/jobseek-crawler@sha256:' + "e" * 64 + '"',
            "MAINTENANCE_PROVENANCE_LABELS=(--label jobseek.maintenance.operation=crawler-deploy)",
            f'ALLOW_BOARD_DISABLES="{allowance}"',
            function,
            "check_forward_board_disables",
        )
    )
    for docker_exit in ("0", "65"):
        result = subprocess.run(
            ["bash", "-c", harness],
            check=False,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PATH": f"{binary_dir}:{os.environ['PATH']}",
                "DOCKER_EXIT": docker_exit,
                "TEST_FORWARD_DATA_SNAPSHOT": str(snapshot),
            },
        )
        assert result.returncode == int(docker_exit), result.stderr
    arguments = args_log.read_text().splitlines()
    assert arguments[:2] == ["run", "--rm"]
    mounts = [arguments[i + 1] for i, item in enumerate(arguments) if item == "-v"]
    assert mounts == [f"{snapshot}:/app/data:ro"]
    assert "LOCAL_DATABASE_URL" in arguments
    image = arguments.index("ghcr.io/colophon-group/jobseek-crawler@sha256:" + "e" * 64)
    assert arguments.index("-v") < image
    assert arguments[image + 1 :] == [
        "go-typesense-exporter",
        "--sync-registry",
        "--check-board-disables",
        *expected_tail,
    ]

    args_log.unlink()
    for missing in ("", str(tmp_path / "absent")):
        result = subprocess.run(
            ["bash", "-c", harness],
            check=False,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PATH": f"{binary_dir}:{os.environ['PATH']}",
                "TEST_FORWARD_DATA_SNAPSHOT": missing,
            },
        )
        assert result.returncode == 1
        assert not args_log.exists()


@pytest.mark.usefixtures("bind_native_deployment_fixture")
def test_deploy_board_disable_refusal_removes_forward_data_snapshot_on_exit(
    tmp_path: Path,
) -> None:
    script = DEPLOY_SH.read_text()
    credential_support = script[
        script.index("cleanup_ghcr_docker_config() {") : script.index("stop_maintenance_window() {")
    ]
    csv_helpers = script[
        script.index("verify_exact_csv_tree() {") : script.index("\nread_exact_release_value() {")
    ]
    forward_helpers = script[
        script.index("prepare_forward_data_snapshot() {") : script.index(
            "\nsnapshot_active_deploy_specs() {"
        )
    ]
    check = script[
        script.index("check_forward_board_disables() {") : script.index(
            "verify_compose_service_image() {"
        )
    ]
    image_data = tmp_path / "image-data"
    image_data.mkdir()
    (image_data / "boards.csv").write_bytes(b"slug\na\n")
    (image_data / "README.md").write_bytes(b"not data\n")
    boards_digest = hashlib.sha256(b"slug\na\n").hexdigest()
    manifest = f"{boards_digest}  boards.csv\n".encode()
    deploy_dir = tmp_path / "deploy"
    deploy_dir.mkdir()
    run_log = tmp_path / "run.log"
    binaries = tmp_path / "bin"
    binaries.mkdir()
    _write_executable(
        binaries / "docker",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'case "$1" in\n'
        "  login) cat >/dev/null ;;\n"
        "  create) printf 'candidate-container\\n' ;;\n"
        '  cp) cp -R "$TEST_IMAGE_DATA/." "$3" ;;\n'
        "  rm) : ;;\n"
        "  run)\n"
        '    for arg in "$@"; do\n'
        '      case "$arg" in\n'
        '        *:/app/data:ro) ls "${arg%%:*}" >"$TEST_RUN_LOG" ;;\n'
        "      esac\n"
        "    done\n"
        "    exit 65 ;;\n"
        "  *) exit 91 ;;\n"
        "esac\n",
    )
    _write_executable(
        binaries / "sha256sum",
        "#!/usr/bin/env python3\n"
        "import hashlib, pathlib, sys\n"
        "path = pathlib.Path(sys.argv[-1])\n"
        "if sys.argv[1:] == ['--strict', '--status', '-c', 'crawler-deploy-tools.sha256']:\n"
        "    for line in path.read_text().splitlines():\n"
        "        digest, name = line.split('  ')\n"
        "        if hashlib.sha256(pathlib.Path(name).read_bytes()).hexdigest() != digest:\n"
        "            sys.exit(1)\n"
        "else:\n"
        "    print(f'{hashlib.sha256(path.read_bytes()).hexdigest()}  {path}')\n",
    )
    harness = "\n".join(
        (
            "set -Eeuo pipefail",
            'DEPLOY_DIR="$TEST_DEPLOY_DIR"',
            'GHCR_DOCKER_CONFIG=""',
            'GHCR_PULL_USERNAME="github-actions[bot]"',
            'GHCR_PULL_TOKEN="short-lived-token"',
            'JOBSEEK_DEPLOY_REVISION="' + "a" * 40 + '"',
            'CRAWLER_IMAGE_REF="ghcr.io/example/crawler@sha256:' + "1" * 64 + '"',
            'JOBSEEK_DATA_CONTRACT_SHA256="$TEST_EXPECTED_CONTRACT"',
            'FORWARD_DATA_STAGING_ROOT=""',
            'FORWARD_DATA_SNAPSHOT=""',
            'FORWARD_DATA_FILES_MANIFEST=""',
            "OWNER=colophon-group",
            'ALLOW_BOARD_DISABLES=""',
            "MAINTENANCE_PROVENANCE_LABELS=(--label jobseek.maintenance.operation=crawler-deploy)",
            credential_support,
            csv_helpers,
            forward_helpers,
            check,
            "initialize_ghcr_docker_config",
            "prepare_forward_data_snapshot",
            "check_forward_board_disables",
            "echo unreachable",
        )
    )
    result = subprocess.run(
        ["bash", "-c", harness],
        check=False,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": f"{binaries}:{os.environ['PATH']}",
            "TEST_DEPLOY_DIR": str(deploy_dir),
            "TEST_IMAGE_DATA": str(image_data),
            "TEST_EXPECTED_CONTRACT": hashlib.sha256(manifest).hexdigest(),
            "TEST_RUN_LOG": str(run_log),
        },
    )
    assert result.returncode == 65, result.stderr
    assert "unreachable" not in result.stdout
    assert run_log.read_text().splitlines() == ["boards.csv"]
    assert list(deploy_dir.glob(".crawler-forward-data-*")) == []
    assert list(deploy_dir.glob(".ghcr-docker-config.*")) == []


def test_legacy_format1_bootstrap_rejects_any_unattested_override_without_mutation(
    tmp_path: Path,
) -> None:
    for kind in ("regular", "dangling"):
        root = tmp_path / kind
        release_root = root / "releases"
        candidates = root / "candidates"
        candidates.mkdir(parents=True)
        legacy, identity = _create_legacy_format1_release(release_root, "legacy.production", "b")
        override = legacy / "rollback-images.override.yml"
        if kind == "regular":
            wrong_ref = "ghcr.io/colophon-group/jobseek-crawler@sha256:" + "f" * 64
            override.write_text(
                f"services:\n  worker-1:\n    image: {wrong_ref}\n", encoding="utf-8"
            )
        else:
            override.symlink_to(root / "missing-override.yml")
        active = root / ".crawler-active-release"
        active.symlink_to(legacy)
        live_env = root / ".env"
        shutil.copyfile(legacy / "environment.env", live_env)
        live_env.chmod(0o600)
        env = _csv_host_test_environment(root, release_root, active, live_env, candidates)
        _install_csv_host_docker(root / "bin")
        sync_log = root / "sync.log"
        env["TEST_CSV_SYNC_LOG"] = str(sync_log)
        previous_revision = "c" * 40
        candidate_id, data_contract, archive_sha = _create_csv_candidate(
            candidates,
            previous_revision,
            74,
            1,
            {"boards.csv": b"slug\nB\n"},
            identity["runtime_contract"],
            [previous_revision, identity["source_revision"]],
        )
        bash = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").exists() else "bash"
        result = subprocess.run(
            [
                bash,
                str(CSV_SYNC_HOST),
                "--bootstrap-current",
                previous_revision,
                identity["runtime_contract"],
                data_contract,
                candidate_id,
                archive_sha,
            ],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )
        assert result.returncode != 0
        assert (
            "format-1 crawler release contains unattested image-override residue" in result.stderr
        )
        assert active.resolve() == legacy.resolve()
        assert not (candidates / candidate_id).exists()
        assert list(release_root.glob("data-*")) == []
        assert not sync_log.exists()
        assert not (root / "journal").exists()


def test_legacy_runtime_bridge_rejects_unbound_evidence_and_cleans_failed_generation(
    tmp_path: Path,
) -> None:
    def setup_case(name: str, *, newline_terminated: bool = True):
        root = tmp_path / name
        release_root = root / "releases"
        candidates = root / "candidates"
        candidates.mkdir(parents=True)
        legacy, identity = _create_legacy_format2_release(
            release_root,
            "legacy.production",
            "b",
            newline_terminated=newline_terminated,
        )
        active = root / ".crawler-active-release"
        active.symlink_to(legacy)
        live_env = root / ".env"
        shutil.copyfile(legacy / "environment.env", live_env)
        live_env.chmod(0o600)
        env = _csv_host_test_environment(root, release_root, active, live_env, candidates)
        _install_csv_host_docker(root / "bin")
        previous_revision = "c" * 40
        candidate_id, data_contract, archive_sha = _create_csv_candidate(
            candidates,
            previous_revision,
            72,
            1,
            {"boards.csv": b"slug\nB\n"},
            identity["runtime_contract"],
            [previous_revision, identity["source_revision"]],
        )
        bash = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").exists() else "bash"
        command = [
            bash,
            str(CSV_SYNC_HOST),
            "--bootstrap-current",
            previous_revision,
            identity["runtime_contract"],
            data_contract,
            candidate_id,
            archive_sha,
        ]
        return release_root, candidates, legacy, active, live_env, env, identity, command

    release_root, _, legacy, active, _, env, identity, command = setup_case("contract")
    wrong_contract = command.copy()
    wrong_contract[4] = "f" * 64
    result = subprocess.run(wrong_contract, check=False, capture_output=True, text=True, env=env)
    assert result.returncode != 0
    assert "CSV candidate archive evidence rejected" in result.stderr
    assert active.resolve() == legacy.resolve()
    assert list(release_root.glob("data-*")) == []

    release_root, _, legacy, active, _, env, _, command = setup_case("revision")
    # The archive remains bound to the exact before revision, but no longer
    # attests the older active deploy revision.
    candidate = Path(env["JOBSEEK_CANDIDATE_ROOT"]) / command[6] / "csv-snapshot.tar"
    extract = tmp_path / "revision-payload"
    with tarfile.open(candidate) as bundle:
        bundle.extractall(extract, filter="data")
    (extract / "runtime-attestation.env").write_text(
        "\n".join(
            (
                "RUNTIME_ATTESTATION_FORMAT_VERSION=1",
                f"PREVIOUS_REVISION={command[3]}",
                f"RUNTIME_CONTRACT_SHA256={command[4]}",
                f"COMPATIBLE_REVISION={command[3]}",
                "",
            )
        ),
        encoding="utf-8",
    )
    with tarfile.open(candidate, "w") as bundle:
        bundle.add(extract / "data", arcname="data")
        bundle.add(extract / "data-files.sha256", arcname="data-files.sha256")
        bundle.add(extract / "runtime-attestation.env", arcname="runtime-attestation.env")
    command[7] = hashlib.sha256(candidate.read_bytes()).hexdigest()
    result = subprocess.run(command, check=False, capture_output=True, text=True, env=env)
    assert result.returncode != 0
    assert "release bridge evidence rejected" in result.stderr
    assert active.resolve() == legacy.resolve()
    assert list(release_root.glob("data-*")) == []

    release_root, _, legacy, active, _, env, _, command = setup_case("image")
    (Path(env["PATH"].split(":", 1)[0]) / "omit-CRAWLER_IMAGE_REF").touch()
    result = subprocess.run(command, check=False, capture_output=True, text=True, env=env)
    assert result.returncode != 0
    assert "does not bind CRAWLER_IMAGE_REF" in result.stderr
    assert active.resolve() == legacy.resolve()
    assert list(release_root.glob("data-*")) == []

    release_root, _, legacy, active, _, env, _, command = setup_case("missing")
    (legacy / "rollback-images.override.yml").unlink()
    result = subprocess.run(command, check=False, capture_output=True, text=True, env=env)
    assert result.returncode != 0
    assert "image override failed verification" in result.stderr
    assert active.resolve() == legacy.resolve()
    assert list(release_root.glob("data-*")) == []

    (
        release_root,
        candidates,
        legacy,
        active,
        live_env,
        env,
        identity,
        command,
    ) = setup_case("cleanup", newline_terminated=False)
    result = subprocess.run(command, check=False, capture_output=True, text=True, env=env)
    assert result.returncode != 0
    assert "not canonically newline-terminated" in result.stderr
    assert active.resolve() == legacy.resolve()
    assert list(release_root.glob("data-*")) == []
    for path in (legacy / "environment.env", legacy / "success.env"):
        path.write_bytes(path.read_bytes() + b"\n")
    _refresh_release_snapshot_digests(legacy)
    shutil.copyfile(legacy / "environment.env", live_env)
    live_env.chmod(0o600)
    repeated_id, repeated_contract, repeated_archive = _create_csv_candidate(
        candidates,
        command[3],
        72,
        1,
        {"boards.csv": b"slug\nB\n"},
        identity["runtime_contract"],
        [command[3], identity["source_revision"]],
    )
    assert (repeated_id, repeated_contract) == (command[6], command[5])
    command[7] = repeated_archive
    retry = subprocess.run(command, check=False, capture_output=True, text=True, env=env)
    assert retry.returncode == 0, retry.stderr
    assert active.resolve() != legacy.resolve()


def test_csv_publication_timeline_does_not_deadlock_across_later_runtime_deploy(
    tmp_path: Path,
) -> None:
    release_root = tmp_path / "releases"
    candidates = tmp_path / "candidates"
    candidates.mkdir()
    runtime_r0 = "1" * 64
    runtime_r1 = "2" * 64
    revision_a = "a" * 40
    revision_b = "b" * 40
    revision_c = "c" * 40
    release_a, data_a = _create_v3_release(
        release_root, "release-a.timeline", runtime_r0, revision_a, "a"
    )
    active = tmp_path / ".crawler-active-release"
    active.symlink_to(release_a)
    live_env = tmp_path / ".env"
    shutil.copyfile(release_a / "environment.env", live_env)
    live_env.chmod(0o600)
    env = _csv_host_test_environment(tmp_path, release_root, active, live_env, candidates)
    bash = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").exists() else "bash"

    # R0/A is live. A delayed D(B) exists when a later runtime-only R1 deploy
    # starts. Bootstrap must retain A as the real rollback state, even though
    # pre-push main now contains B.
    candidate_b, data_b, archive_b = _create_csv_candidate(
        candidates, revision_b, 10, 1, {"boards.csv": b"slug\nb\n"}
    )
    bootstrap_b = subprocess.run(
        [
            bash,
            str(CSV_SYNC_HOST),
            "--bootstrap-current",
            revision_b,
            runtime_r0,
            data_b,
            candidate_b,
            archive_b,
        ],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert bootstrap_b.returncode == 0, bootstrap_b.stderr
    assert active.resolve() == release_a.resolve()
    assert not (candidates / candidate_b).exists()

    # Model the successful R1 full deploy: its immutable image contains B.
    # The delayed D(B) job remains bound to R0, but can now finish as an exact
    # data-contract no-op instead of waiting forever for runtime R0.
    release_b, release_b_contract = _create_v3_release(
        release_root, "release-b.timeline", runtime_r1, revision_b, "b"
    )
    assert release_b_contract == data_b
    active.unlink()
    active.symlink_to(release_b)
    shutil.copyfile(release_b / "environment.env", live_env)
    live_env.chmod(0o600)
    candidate_b, repeated_data_b, archive_b = _create_csv_candidate(
        candidates, revision_b, 10, 1, {"boards.csv": b"slug\nb\n"}
    )
    assert repeated_data_b == data_b
    delayed_command = [
        bash,
        str(CSV_SYNC_HOST),
        revision_b,
        runtime_r0,
        data_b,
        candidate_b,
        archive_b,
    ]
    delayed_check = subprocess.run(
        [*delayed_command, "--check-runtime"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert delayed_check.returncode == 0, delayed_check.stderr
    delayed_publish = subprocess.run(
        delayed_command, check=False, capture_output=True, text=True, env=env
    )
    assert delayed_publish.returncode == 0, delayed_publish.stderr
    assert active.resolve() == release_b.resolve()
    assert not (candidates / candidate_b).exists()

    # A failed later C candidate correctly leaves B active. A subsequent full
    # deploy with yet another pre-push snapshot must still retain B as rollback
    # evidence instead of demanding equality with mutable main.
    candidate_c, data_c, archive_c = _create_csv_candidate(
        candidates, revision_c, 11, 1, {"boards.csv": b"slug\nc\n"}
    )
    bootstrap_c = subprocess.run(
        [
            bash,
            str(CSV_SYNC_HOST),
            "--bootstrap-current",
            revision_c,
            runtime_r1,
            data_c,
            candidate_c,
            archive_c,
        ],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert bootstrap_c.returncode == 0, bootstrap_c.stderr
    assert active.resolve() == release_b.resolve()
    assert not (candidates / candidate_c).exists()


def test_csv_publication_rejects_tree_a_claiming_active_contract_b_before_noop(
    tmp_path: Path,
) -> None:
    release_root = tmp_path / "releases"
    candidates = tmp_path / "candidates"
    candidates.mkdir()
    runtime = "1" * 64
    revision_b = "b" * 40
    release_b, data_b = _create_v3_release(
        release_root, "release-b.contract", runtime, revision_b, "b"
    )
    active = tmp_path / ".crawler-active-release"
    active.symlink_to(release_b)
    live_env = tmp_path / ".env"
    shutil.copyfile(release_b / "environment.env", live_env)
    live_env.chmod(0o600)
    revision_a = "a" * 40
    candidate_a, data_a, archive_a = _create_csv_candidate(
        candidates, revision_a, 20, 1, {"boards.csv": b"slug\na\n"}
    )
    assert data_a != data_b
    env = _csv_host_test_environment(tmp_path, release_root, active, live_env, candidates)
    bash = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").exists() else "bash"
    command = [
        bash,
        str(CSV_SYNC_HOST),
        revision_a,
        runtime,
        data_b,
        candidate_a,
        archive_a,
    ]
    for args in ([*command, "--check-runtime"], command):
        result = subprocess.run(args, check=False, capture_output=True, text=True, env=env)
        assert result.returncode != 0
        assert "CSV candidate archive evidence rejected" in result.stderr
        assert "already committed" not in result.stderr
    assert active.resolve() == release_b.resolve()
    assert (candidates / candidate_a).exists()
    assert list(release_root.glob(f"data-{revision_a}.*")) == []


@pytest.mark.usefixtures("bind_native_deployment_fixture")
def test_full_deploy_rejects_image_tree_a_claiming_git_contract_b(tmp_path: Path) -> None:
    script = DEPLOY_SH.read_text()
    csv_helpers = script[
        script.index("verify_exact_csv_tree() {") : script.index("\nread_exact_release_value() {")
    ]
    forward_helpers = script[
        script.index("prepare_forward_data_snapshot() {") : script.index(
            "\nsnapshot_active_deploy_specs() {"
        )
    ]
    image_data = tmp_path / "image-data"
    image_data.mkdir()
    (image_data / "boards.csv").write_bytes(b"slug\na\n")
    b_digest = hashlib.sha256(b"slug\nb\n").hexdigest()
    b_manifest = f"{b_digest}  boards.csv\n".encode()
    expected_contract_b = hashlib.sha256(b_manifest).hexdigest()
    binaries = tmp_path / "bin"
    binaries.mkdir()
    _write_executable(
        binaries / "docker",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'case "$1" in\n'
        "  create) printf 'candidate-container\\n' ;;\n"
        '  cp) cp -R "$TEST_IMAGE_DATA/." "$3" ;;\n'
        "  rm) : ;;\n"
        "  *) exit 91 ;;\n"
        "esac\n",
    )
    _write_executable(
        binaries / "sha256sum",
        "#!/usr/bin/env python3\n"
        "import hashlib, pathlib, sys\n"
        "path = pathlib.Path(sys.argv[-1])\n"
        "if sys.argv[1:] == ['--strict', '--status', '-c', 'crawler-deploy-tools.sha256']:\n"
        "    for line in path.read_text().splitlines():\n"
        "        digest, name = line.split('  ')\n"
        "        if hashlib.sha256(pathlib.Path(name).read_bytes()).hexdigest() != digest:\n"
        "            sys.exit(1)\n"
        "else:\n"
        "    print(f'{hashlib.sha256(path.read_bytes()).hexdigest()}  {path}')\n",
    )
    harness = "\n".join(
        (
            "set -euo pipefail",
            'DEPLOY_DIR="$TEST_DEPLOY_DIR"',
            'JOBSEEK_DEPLOY_REVISION="' + "a" * 40 + '"',
            'CRAWLER_IMAGE_REF="ghcr.io/example/crawler@sha256:' + "1" * 64 + '"',
            'JOBSEEK_DATA_CONTRACT_SHA256="$TEST_EXPECTED_CONTRACT"',
            'FORWARD_DATA_STAGING_ROOT=""',
            'FORWARD_DATA_SNAPSHOT=""',
            'FORWARD_DATA_FILES_MANIFEST=""',
            csv_helpers,
            forward_helpers,
            "set +e",
            "prepare_forward_data_snapshot",
            "prepare_status=$?",
            "set -e",
            'test "$prepare_status" -ne 0',
            'test -n "$FORWARD_DATA_STAGING_ROOT"',
            'test -d "$FORWARD_DATA_STAGING_ROOT"',
            "cleanup_forward_data_snapshot",
            'test ! -e "$FORWARD_DATA_STAGING_ROOT"',
        )
    )
    result = subprocess.run(
        ["bash", "-c", harness],
        check=False,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": f"{binaries}:{os.environ['PATH']}",
            "TEST_DEPLOY_DIR": str(tmp_path),
            "TEST_IMAGE_DATA": str(image_data),
            "TEST_EXPECTED_CONTRACT": expected_contract_b,
        },
    )
    assert result.returncode == 0, result.stderr
    assert "does not match the expected data contract" in result.stderr
    assert list(tmp_path.glob(".crawler-forward-data-*")) == []


def test_publication_retention_preserves_live_journal_rollback_and_inflight_state(
    tmp_path: Path,
) -> None:
    release_root = tmp_path / "releases"
    candidate_root = tmp_path / "candidates"
    candidate_root.mkdir()
    old = 1_700_000_000
    runtime = "1" * 64
    active_release, _ = _create_v3_release(
        release_root, f"release-{'a' * 40}.active", runtime, "a" * 40, "active"
    )
    valid_rollback, _ = _create_v3_release(
        release_root, f"release-{'b' * 40}.rollback", runtime, "b" * 40, "rollback"
    )
    valid_newest, _ = _create_v3_release(
        release_root, f"release-{'c' * 40}.newest", runtime, "c" * 40, "newest"
    )
    journal_previous = release_root / f"data-{'d' * 40}.journal-previous"
    journal_target = release_root / f"data-{'e' * 40}.journal-target"
    explicit_rollback = release_root / f"data-{'f' * 40}.explicit"
    for generation in (journal_previous, journal_target, explicit_rollback):
        generation.mkdir()
        (generation / "partial-residue.bin").touch()
        os.truncate(generation / "partial-residue.bin", 7_400_000)
    corrupt_newest = []
    for index in range(5):
        generation, _ = _create_v3_release(
            release_root,
            f"release-{'1' * 40}.corrupt-{index}",
            runtime,
            f"{index + 1:040x}",
            f"corrupt-{index}",
        )
        # These look complete but fail the same digest/tree verifier used for
        # active generations, so they must not consume the safe keep window.
        (generation / "data" / "boards.csv").write_text(
            f"slug\ntampered-{index}\n", encoding="utf-8"
        )
        corrupt_newest.append(generation)
    ordered = [
        active_release,
        journal_previous,
        journal_target,
        explicit_rollback,
        valid_rollback,
        *corrupt_newest,
        valid_newest,
    ]
    for index, generation in enumerate(ordered):
        os.utime(generation, (old + index, old + index))
    active = tmp_path / ".crawler-active-release"
    active.symlink_to(active_release)
    live_env = tmp_path / ".env"
    shutil.copyfile(active_release / "environment.env", live_env)
    live_env.chmod(0o600)
    journal = tmp_path / "journal"
    journal.write_text(
        "\n".join(
            (
                "PUBLICATION_FORMAT_VERSION=1",
                "SYNC_SUCCEEDED=0",
                "RECOVERY_ACTION=restore-previous",
                f"PREVIOUS_RELEASE={journal_previous}",
                f"TARGET_RELEASE={journal_target}",
                "",
            )
        ),
        encoding="utf-8",
    )
    journal.chmod(0o600)

    revision = "d" * 40
    protected_candidate = f"{revision}-1-1"
    stale_candidate = f"{revision}-2-1"
    young_candidate = f"{revision}-3-1"
    for candidate in (protected_candidate, stale_candidate, young_candidate):
        path = candidate_root / candidate
        path.mkdir()
        (path / "csv-snapshot.tar").touch()
        os.truncate(path / "csv-snapshot.tar", 7_400_000)
    os.utime(candidate_root / protected_candidate, (old, old))
    os.utime(candidate_root / stale_candidate, (old, old))
    external = tmp_path / "must-not-delete"
    external.mkdir()
    (external / "sentinel").write_text("safe", encoding="utf-8")
    (candidate_root / f"{'e' * 40}-4-1").symlink_to(external)
    (release_root / "legacy.unsafe-link").symlink_to(external)
    protected_forward = tmp_path / f".crawler-forward-data-{'a' * 40}.inflight"
    stale_forward = tmp_path / f".crawler-forward-data-{'b' * 40}.stale"
    young_forward = tmp_path / f".crawler-forward-data-{'c' * 40}.young"
    for staging in (protected_forward, stale_forward, young_forward):
        staging.mkdir()
        (staging / "data-residue.bin").touch()
        os.truncate(staging / "data-residue.bin", 7_400_000)
    os.utime(protected_forward, (old, old))
    os.utime(stale_forward, (old, old))
    (tmp_path / f".crawler-forward-data-{'d' * 40}.unsafe").symlink_to(external)

    env = _csv_host_test_environment(tmp_path, release_root, active, live_env, candidate_root)
    env.update(
        {
            "JOBSEEK_PUBLICATION_KEEP_GENERATIONS": "2",
            "JOBSEEK_PUBLICATION_GRACE_SECONDS": "3600",
        }
    )
    bash = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").exists() else "bash"

    result = subprocess.run(
        [
            bash,
            str(CSV_SYNC_HOST),
            "--prune-only",
            str(explicit_rollback),
            protected_candidate,
            str(protected_forward),
        ],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    for preserved in (
        active_release,
        journal_previous,
        journal_target,
        explicit_rollback,
        valid_rollback,
        valid_newest,
    ):
        assert preserved.exists()
    assert all(not generation.exists() for generation in corrupt_newest)
    assert (candidate_root / protected_candidate).exists()
    assert not (candidate_root / stale_candidate).exists()
    assert (candidate_root / young_candidate).exists()
    assert protected_forward.exists()
    assert not stale_forward.exists()
    assert young_forward.exists()
    assert (external / "sentinel").read_text(encoding="utf-8") == "safe"


def test_publication_retention_fails_closed_on_malformed_journal(tmp_path: Path) -> None:
    release_root = tmp_path / "releases"
    candidate_root = tmp_path / "candidates"
    release = release_root / f"release-{'a' * 40}.active"
    stale = release_root / f"data-{'b' * 40}.stale"
    release.mkdir(parents=True)
    stale.mkdir()
    candidate_root.mkdir()
    active = tmp_path / ".crawler-active-release"
    active.symlink_to(release)
    journal = tmp_path / "journal"
    journal.write_text(
        "PUBLICATION_FORMAT_VERSION=1\nPUBLICATION_FORMAT_VERSION=1\n",
        encoding="utf-8",
    )
    journal.chmod(0o600)
    bash = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").exists() else "bash"
    result = subprocess.run(
        [bash, str(CSV_SYNC_HOST), "--prune-only"],
        check=False,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "JOBSEEK_DEPLOY_DIR": str(tmp_path),
            "JOBSEEK_ACTIVE_RELEASE_POINTER": str(active),
            "JOBSEEK_ACTIVE_RELEASE_ROOT": str(release_root),
            "JOBSEEK_PUBLICATION_JOURNAL": str(journal),
            "JOBSEEK_CANDIDATE_ROOT": str(candidate_root),
            "JOBSEEK_PUBLICATION_KEEP_GENERATIONS": "1",
            "JOBSEEK_PUBLICATION_GRACE_SECONDS": "0",
        },
    )
    assert result.returncode != 0
    assert stale.exists()


def test_publication_retention_preserves_three_distinct_runtime_image_pairs(
    tmp_path: Path,
) -> None:
    release_root = tmp_path / "releases"
    candidates = tmp_path / "candidates"
    candidates.mkdir()
    obsolete, _ = _create_full_deploy_v3_release(release_root, f"release-{'c' * 40}.obsolete", "c")
    rollback_two, _ = _create_full_deploy_v3_release(
        release_root, f"release-{'d' * 40}.rollback-two", "d"
    )
    rollback_one, _ = _create_full_deploy_v3_release(
        release_root, f"release-{'e' * 40}.rollback-one", "e"
    )
    active_release, _ = _create_full_deploy_v3_release(
        release_root, f"release-{'f' * 40}.active", "f"
    )
    generations = [obsolete, rollback_two, rollback_one, active_release]
    for index in range(6):
        duplicate = release_root / f"data-{'a' * 40}.active-copy-{index}"
        shutil.copytree(active_release, duplicate)
        generations.append(duplicate)
    for index, generation in enumerate(generations, start=1):
        os.utime(generation, (index, index))

    active = tmp_path / ".crawler-active-release"
    active.symlink_to(active_release)
    live_env = tmp_path / ".env"
    shutil.copyfile(active_release / "environment.env", live_env)
    live_env.chmod(0o600)
    env = _csv_host_test_environment(tmp_path, release_root, active, live_env, candidates)
    env.update(
        {
            "JOBSEEK_PUBLICATION_KEEP_GENERATIONS": "2",
            "JOBSEEK_PUBLICATION_GRACE_SECONDS": "0",
        }
    )
    bash = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").exists() else "bash"

    result = subprocess.run(
        [bash, str(CSV_SYNC_HOST), "--prune-only"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert active_release.exists()
    assert rollback_one.exists()
    assert rollback_two.exists()
    assert not obsolete.exists()


def test_csv_snapshot_verifier_rejects_tamper_residue_and_deleted_files(
    tmp_path: Path,
) -> None:
    sync_host = CSV_SYNC_HOST.read_text()
    verifier = sync_host[
        sync_host.index("verify_exact_csv_tree() {") : sync_host.index(
            "\nresolve_active_release() {"
        )
    ]
    data = tmp_path / "data"
    data.mkdir()
    boards = data / "boards.csv"
    companies = data / "companies.csv"
    boards.write_text("slug\nb\n", encoding="utf-8")
    companies.write_text("slug\nc\n", encoding="utf-8")
    manifest = tmp_path / "data-files.sha256"

    def rewrite_manifest() -> None:
        rows = sorted(
            (path.name, hashlib.sha256(path.read_bytes()).hexdigest())
            for path in data.iterdir()
            if path.suffix == ".csv"
        )
        manifest.write_text(
            "".join(f"{digest}  {name}\n" for name, digest in rows),
            encoding="utf-8",
        )

    def verify() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "bash",
                "-c",
                f'{verifier}\nverify_exact_csv_tree "$1" "$2"',
                "_",
                str(data),
                str(manifest),
            ],
            check=False,
            capture_output=True,
            text=True,
        )

    rewrite_manifest()
    assert verify().returncode == 0
    boards.write_text("slug\ntampered\n", encoding="utf-8")
    assert verify().returncode != 0
    boards.write_text("slug\nb\n", encoding="utf-8")
    (data / "failed-candidate.csv").write_text("slug\nresidue\n", encoding="utf-8")
    assert verify().returncode != 0
    (data / "failed-candidate.csv").unlink()
    companies.unlink()
    assert verify().returncode != 0


def test_csv_host_rejects_archive_digest_mismatch_and_live_env_drift(
    tmp_path: Path,
) -> None:
    release_root = tmp_path / "releases"
    release = release_root / "release-a"
    release.mkdir(parents=True)
    compose = release / "docker-compose.yml"
    environment = release / "environment.env"
    success = release / "success.env"
    compose.write_text("services: {}\n", encoding="utf-8")
    runtime_contract = "a" * 64
    environment.write_text(
        "\n".join(
            (
                "CRAWLER_IMAGE_REF=ghcr.io/colophon-group/jobseek-crawler@sha256:" + "b" * 64,
                f"JOBSEEK_RUNTIME_CONTRACT_SHA256={runtime_contract}",
                "LOCAL_DATABASE_URL=postgresql://local",
                "WEB_DATABASE_URL=postgresql://web",
                "TYPESENSE_HOST=typesense",
                "TYPESENSE_PORT=8108",
                "TYPESENSE_PROTOCOL=http",
                "TYPESENSE_OPERATIONS_KEY=secret",
                "",
            )
        ),
        encoding="utf-8",
    )
    environment.chmod(0o600)
    success.write_text(f"JOBSEEK_RUNTIME_CONTRACT_SHA256={runtime_contract}\n", encoding="utf-8")
    data = release / "data"
    data.mkdir()
    (data / "boards.csv").write_text("slug\ncommitted\n", encoding="utf-8")
    data_file_digest = hashlib.sha256((data / "boards.csv").read_bytes()).hexdigest()
    data_manifest = release / "data-files.sha256"
    data_manifest.write_text(f"{data_file_digest}  boards.csv\n", encoding="utf-8")
    compose_digest = hashlib.sha256(compose.read_bytes()).hexdigest()
    env_digest = hashlib.sha256(environment.read_bytes()).hexdigest()
    success_digest = hashlib.sha256(success.read_bytes()).hexdigest()
    (release / "docker-compose.sha256").write_text(f"{compose_digest}\n", encoding="utf-8")
    (release / "environment.sha256").write_text(f"{env_digest}\n", encoding="utf-8")
    (release / "release.manifest").write_text(
        "\n".join(
            (
                "RELEASE_FORMAT_VERSION=3",
                f"COMPOSE_SHA256={compose_digest}",
                f"ENVIRONMENT_SHA256={env_digest}",
                f"SUCCESS_SHA256={success_digest}",
                f"DATA_FILES_SHA256={hashlib.sha256(data_manifest.read_bytes()).hexdigest()}",
                f"DATA_CONTRACT_SHA256={hashlib.sha256(data_manifest.read_bytes()).hexdigest()}",
                f"DATA_REVISION={'e' * 40}",
                "HAS_IMAGE_OVERRIDE=0",
                "",
            )
        ),
        encoding="utf-8",
    )
    active = tmp_path / ".crawler-active-release"
    active.symlink_to(release)
    live_env = tmp_path / ".env"
    shutil.copyfile(environment, live_env)
    live_env.chmod(0o600)
    candidates = tmp_path / "candidates"
    revision = "c" * 40
    candidate_id = f"{revision}-1-1"
    candidate = candidates / candidate_id
    candidate.mkdir(parents=True)
    (candidate / "csv-snapshot.tar").write_bytes(b"tampered archive")
    binaries = tmp_path / "bin"
    binaries.mkdir()
    _write_executable(
        binaries / "stat",
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "print(oct(os.stat(sys.argv[-1]).st_mode & 0o777)[2:])\n",
    )
    _write_executable(
        binaries / "sha256sum",
        "#!/usr/bin/env python3\n"
        "import hashlib, pathlib, sys\n"
        "path = pathlib.Path(sys.argv[-1])\n"
        "if sys.argv[1:] == ['--strict', '--status', '-c', 'crawler-deploy-tools.sha256']:\n"
        "    for line in path.read_text().splitlines():\n"
        "        digest, name = line.split('  ')\n"
        "        if hashlib.sha256(pathlib.Path(name).read_bytes()).hexdigest() != digest:\n"
        "            sys.exit(1)\n"
        "else:\n"
        "    print(f'{hashlib.sha256(path.read_bytes()).hexdigest()}  {path}')\n",
    )
    bash = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").exists() else "bash"
    command = [
        bash,
        str(CSV_SYNC_HOST),
        revision,
        runtime_contract,
        "f" * 64,
        candidate_id,
        "0" * 64,
    ]
    env = {
        **os.environ,
        "PATH": f"{binaries}:{os.environ['PATH']}",
        "JOBSEEK_DEPLOY_DIR": str(tmp_path),
        "JOBSEEK_DEPLOY_ENV": str(live_env),
        "JOBSEEK_ACTIVE_RELEASE_POINTER": str(active),
        "JOBSEEK_ACTIVE_RELEASE_ROOT": str(release_root),
        "JOBSEEK_PUBLICATION_JOURNAL": str(tmp_path / "journal"),
        "JOBSEEK_CANDIDATE_ROOT": str(candidates),
    }
    mismatch = subprocess.run(command, check=False, capture_output=True, text=True, env=env)
    assert mismatch.returncode != 0
    assert "CSV candidate archive digest mismatch" in mismatch.stderr
    assert active.resolve() == release.resolve()

    shutil.rmtree(candidate)
    candidate_id, valid_contract, valid_archive = _create_csv_candidate(
        candidates, revision, 1, 1, {"boards.csv": b"slug\ncommitted\n"}
    )
    drift_command = [
        bash,
        str(CSV_SYNC_HOST),
        revision,
        runtime_contract,
        valid_contract,
        candidate_id,
        valid_archive,
    ]
    live_env.write_text(environment.read_text() + "UNCOMMITTED=value\n", encoding="utf-8")
    drift = subprocess.run(
        [*drift_command, "--check-runtime"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert drift.returncode != 0
    assert "live crawler environment drifted from committed release" in drift.stderr


def test_data_publication_journals_sync_before_atomic_promotion() -> None:
    sync_host = CSV_SYNC_HOST.read_text()
    publication = sync_host[sync_host.rindex("previous_release=") :]
    prepared = publication.index(
        'write_journal 0 "$previous_release" "$candidate_generation" restore-previous'
    )
    sync = publication.index('sync_release_data "$candidate_generation" csv-sync')
    succeeded = publication.index(
        'write_journal 1 "$previous_release" "$candidate_generation" restore-previous'
    )
    promote = publication.index('activate_release_generation "$candidate_generation"')
    assert prepared < sync < succeeded < promote
    assert "recover_publication" in sync_host.partition("cleanup() {")[2].partition("}")[0]
    recovery = sync_host[
        sync_host.index("recover_publication() (") : sync_host.index(
            "\nprepare_candidate_generation() {"
        )
    ]
    assert 'sync_release_data "$previous" recovery-sync' in recovery
    assert 'sync_release_data "$target" recovery-sync' in recovery


def test_full_deploy_bootstraps_exact_prior_data_before_arming_rollback() -> None:
    deploy = DEPLOY_SH.read_text()
    workflow = DEPLOY_WORKFLOW.read_text()
    snapshot = deploy.index("\nif ! snapshot_active_deploy_specs; then\n")
    arm = deploy.index("\narm_deploy_rollback\n", snapshot)
    activation = deploy.index("\nactivate_staged_deploy_specs\n", arm)
    bootstrap = deploy.index("--bootstrap-current")
    verify = deploy.index("\nverify_active_deploy_snapshot\n", bootstrap)
    assert snapshot < arm < activation < bootstrap < verify
    assert "Build exact pre-deploy CSV rollback candidate" in workflow
    assert "${{ github.event.before }}" in workflow
    assert "JOBSEEK_PREVIOUS_RUNTIME_CONTRACT_SHA256" in workflow
    assert "JOBSEEK_PREVIOUS_DATA_CONTRACT_SHA256" in workflow
    assert "JOBSEEK_PREVIOUS_DATA_ARCHIVE_SHA256" in workflow
    assert "--runtime-attestation-out" in workflow
    assert "data data-files.sha256 runtime-attestation.env" in workflow
    assert "scripts/verify-crawler-release-bridge.py" in workflow
    assert "scripts/verify-crawler-release-bridge.py" in deploy
    assert "LEGACY_BRIDGE_FORMAT_VERSION=1" in CSV_SYNC_HOST.read_text()
    assert "promote-target" in CSV_SYNC_HOST.read_text()


@pytest.mark.timeout(90)
@pytest.mark.usefixtures("bind_native_deployment_fixture")
def test_first_bridge_rollout_restores_absent_specs_and_retries_without_a_loop(
    tmp_path: Path,
) -> None:
    script = DEPLOY_SH.read_text()
    verification_helpers = script[
        script.index("verify_active_snapshot_file() {") : script.index(
            "\nwrite_exact_csv_manifest() {"
        )
    ]
    release_helpers = script[
        script.index("read_exact_release_value() {") : script.index(
            "\npublish_legacy_success_marker() {"
        )
    ]
    spec_transaction = script[
        script.index("snapshot_active_deploy_specs() {") : script.index(
            "\nreconciliation_wrapper_is_compatible() {"
        )
    ]
    rollback_support = script[
        script.index("configure_rollback_compose_contract() {") : script.index(
            "rollback_deploy() {"
        )
    ]
    rollback = (
        DEPLOY_HELPERS_SH.read_text()
        + "\n"
        + script[script.index("rollback_deploy() {") : script.index("arm_deploy_rollback() {")]
    )
    arm = script[
        script.index("arm_deploy_rollback() {") : script.index("disarm_deploy_rollback() {")
    ]

    deploy_dir = tmp_path / "deploy"
    incoming = tmp_path / "incoming"
    release_root = deploy_dir / "releases"
    candidates = deploy_dir / "candidates"
    binary_dir = deploy_dir / "bin"
    for directory in (deploy_dir, incoming, release_root, candidates, binary_dir):
        directory.mkdir(parents=True, exist_ok=True)
    legacy, identity = _create_legacy_format2_release(release_root, "legacy.production", "b")
    active = deploy_dir / ".crawler-active-release"
    active.symlink_to(legacy)
    live_env = deploy_dir / ".env"
    shutil.copyfile(legacy / "environment.env", live_env)
    live_env.chmod(0o600)

    spec_files = (
        "deploy.sh",
        "deploy_helpers.sh",
        "docker-compose.yml",
        "alloy.river",
        "scripts/postgresql-operational-preflight.py",
        "scripts/verify-crawler-release-bridge.py",
        "scripts/native-deploy-tools.sh",
        "scripts/crawler-deploy-tools-amd64",
        "scripts/crawler-deploy-tools-arm64",
        "scripts/crawler-deploy-tools.source",
        "scripts/crawler-deploy-tools.sha256",
    )
    base_specs = {
        "deploy.sh": (b"#!/bin/sh\n# old deploy\n", 0o755),
        "deploy_helpers.sh": (b"#!/bin/sh\n# old helpers\n", 0o755),
        "docker-compose.yml": ((legacy / "docker-compose.yml").read_bytes(), 0o644),
        "alloy.river": (b"// old alloy\n", 0o644),
        "scripts/postgresql-operational-preflight.py": (
            b"#!/usr/bin/env python3\n# old preflight\n",
            0o755,
        ),
    }
    for relative, (content, mode) in base_specs.items():
        target = deploy_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        target.chmod(mode)
    for relative in spec_files:
        target = incoming / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if relative == "scripts/verify-crawler-release-bridge.py":
            target.write_bytes(BRIDGE_VERIFIER.read_bytes())
        elif relative == "docker-compose.yml":
            target.write_bytes((legacy / "docker-compose.yml").read_bytes())
        else:
            target.write_text(f"new:{relative}\n", encoding="utf-8")
        target.chmod(0o755 if relative.endswith((".sh", ".py")) else 0o644)
    pool_source = incoming / "rollback-pool-budget.override.yml"
    pool_source.write_text("services: {}\n", encoding="utf-8")
    pool_override = deploy_dir / ".crawler-rollback-pool-budget.override.yml"
    pool_override.write_text("services: {}\n", encoding="utf-8")
    rollback_env = deploy_dir / ".env.rollback"
    rollback_archive = deploy_dir / ".deploy-spec.rollback.tar"
    sync_log = deploy_dir / "sync.log"
    events = deploy_dir / "events.log"
    test_home = tmp_path / "home"
    test_tmp = tmp_path / "tmp"
    test_home.mkdir()
    test_tmp.mkdir()

    _install_release_verifier_tools(binary_dir)
    _write_executable(
        binary_dir / "docker",
        "#!/usr/bin/env python3\n"
        "from pathlib import Path\n"
        "import os, sys\n"
        f"events = Path({str(events)!r})\n"
        "args = sys.argv[1:]\n"
        "if args[:1] == ['ps'] and '--no-trunc' in args:\n"
        "    print('a' * 64 + ' browser-1'); sys.exit(0)\n"
        "if args[:2] == ['image', 'inspect']:\n"
        "    assert args[-1].startswith('ghcr.io/colophon-group/jobseek-crawler@sha256:')\n"
        "    print('v1' if 'native-maintenance' in args[3] else '')\n"
        "elif args[:1] == ['compose'] and 'config' in args and '--images' in args:\n"
        "    env_file = Path(args[args.index('--env-file') + 1])\n"
        "    values = {}\n"
        "    for line in env_file.read_text().splitlines():\n"
        "        if '=' in line: values.setdefault(*line.split('=', 1))\n"
        "    for key in ('CRAWLER_IMAGE_REF', 'BROWSER_IMAGE_REF', 'SHIM_IMAGE_REF'):\n"
        "        print(values[key])\n"
        "elif args[:1] == ['compose'] and 'config' in args and '--services' in args:\n"
        "    print('redis\\nworker-1\\nworker-2\\nworker-3\\n'"
        " 'browser-1\\nexporter\\ndrain\\nalloy')\n"
        "elif args[:1] == ['run']:\n"
        "    volume = next(item for item in args if item.endswith(':/app/data:ro'))\n"
        "    log = os.environ.get('TEST_CSV_SYNC_LOG')\n"
        "    if log: Path(log).write_text(volume.split(':', 1)[0] + '\\n')\n"
        "elif args[:1] == ['stop'] or (args[:1] == ['compose'] and 'stop' in args):\n"
        "    with events.open('a') as output: output.write('stop\\n')\n"
        "elif args[:1] == ['compose'] and 'up' in args:\n"
        "    with events.open('a') as output: output.write('up\\n')\n"
        "else:\n"
        "    raise AssertionError(args)\n",
    )

    previous_revision = "c" * 40

    def create_candidate() -> tuple[str, str, str]:
        return _create_csv_candidate(
            candidates,
            previous_revision,
            91,
            1,
            {"boards.csv": b"slug\nB\n"},
            identity["runtime_contract"],
            [previous_revision, identity["source_revision"]],
        )

    candidate_id, data_contract, archive_sha = create_candidate()
    bash = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").exists() else "bash"
    staged_verifier = incoming / "scripts/verify-crawler-release-bridge.py"
    active_verifier = deploy_dir / "scripts/verify-crawler-release-bridge.py"

    def run_rollout(fail_at: str, supplied_archive_sha: str) -> subprocess.CompletedProcess[str]:
        harness = "\n".join(
            (
                "set -Eeuo pipefail",
                'OWNER="colophon-group"',
                f'DEPLOY_DIR="{deploy_dir}"',
                f'INCOMING_DIR="{incoming}"',
                f'STAGED_BRIDGE_VERIFIER="{staged_verifier}"',
                f'ACTIVE_BRIDGE_VERIFIER="{active_verifier}"',
                'BRIDGE_VERIFIER="$STAGED_BRIDGE_VERIFIER"',
                f'ENV_FILE="{live_env}"',
                f'ACTIVE_RELEASE_ROOT="{release_root}"',
                f'ACTIVE_RELEASE_POINTER="{active}"',
                'ACTIVE_RELEASE_DIR=""',
                'ACTIVE_COMPOSE_SNAPSHOT=""',
                'ACTIVE_COMPOSE_SNAPSHOT_SHA256=""',
                'ACTIVE_ENV_SNAPSHOT=""',
                'ACTIVE_ENV_SNAPSHOT_SHA256=""',
                'ACTIVE_RELEASE_MANIFEST=""',
                'ACTIVE_RELEASE_FORMAT=""',
                'ACTIVE_IMAGE_OVERRIDE=""',
                'ACTIVE_DATA_SNAPSHOT=""',
                'ACTIVE_DATA_FILES_MANIFEST=""',
                'DEPLOY_SUCCESS_FILE=""',
                f'ROLLBACK_ENV_FILE="{rollback_env}"',
                f'ROLLBACK_SPEC_ARCHIVE="{rollback_archive}"',
                f'ROLLBACK_SPEC_PRESENCE_NAME="{DEPLOY_SPEC_PRESENCE_NAME}"',
                "DEPLOY_SPEC_FILES=(" + " ".join(f'"{item}"' for item in spec_files) + ")",
                f'ROLLBACK_POOL_OVERRIDE_SOURCE="{pool_source}"',
                f'ROLLBACK_POOL_OVERRIDE="{pool_override}"',
                'ROLLBACK_ACTIVE_RELEASE_TARGET=""',
                'ROLLBACK_ACTIVE_IMAGE_OVERRIDE=""',
                'ROLLBACK_SYNC_WEB_DATABASE_URL=""',
                "FORWARD_SYNC_STARTED=0",
                "ENV_FILE_WAS_PRESENT=0",
                "ROLLBACK_ARMED=0",
                "ROLLBACK_RUNNING=0",
                'COMPOSE_PROJECT_NAME="deploy"',
                'MAINTENANCE_MARKER_NAME=""',
                verification_helpers,
                release_helpers,
                spec_transaction,
                (REPO_ROOT / "apps/crawler/scripts/native-deploy-tools.sh").read_text(),
                rollback_support,
                rollback,
                arm,
                "wait_for_rollback_core_services() { :; }",
                "publish_legacy_success_marker() { :; }",
                "stop_maintenance_window() { :; }",
                "verify_active_deploy_snapshot",
                'ROLLBACK_ACTIVE_RELEASE_TARGET="$ACTIVE_RELEASE_DIR"',
                'ROLLBACK_ACTIVE_IMAGE_OVERRIDE="$ACTIVE_IMAGE_OVERRIDE"',
                'rm -f "$ROLLBACK_ENV_FILE" "$ROLLBACK_SPEC_ARCHIVE"',
                'if [[ "$FAIL_AT" == snapshot ]]; then',
                '  ROLLBACK_SPEC_ARCHIVE="$DEPLOY_DIR/missing/rollback.tar"',
                "fi",
                "if ! snapshot_active_deploy_specs; then",
                '  rm -f "$ROLLBACK_ENV_FILE" "$ROLLBACK_SPEC_ARCHIVE"',
                "  exit 91",
                "fi",
                "ENV_FILE_WAS_PRESENT=1",
                'install -m 0600 "$ACTIVE_ENV_SNAPSHOT" "$ROLLBACK_ENV_FILE"',
                "arm_deploy_rollback",
                "activate_staged_deploy_specs",
                '[[ "$FAIL_AT" != activation ]] || false',
                'BRIDGE_VERIFIER="$ACTIVE_BRIDGE_VERIFIER"',
                'export JOBSEEK_BRIDGE_VERIFIER="$ACTIVE_BRIDGE_VERIFIER"',
                f'bootstrap_sha="{supplied_archive_sha}"',
                f'"{bash}" "{CSV_SYNC_HOST}" --bootstrap-current "{previous_revision}" '
                f'"{identity["runtime_contract"]}" "{data_contract}" "{candidate_id}" '
                '"$bootstrap_sha"',
                "verify_active_deploy_snapshot",
                'ROLLBACK_ACTIVE_RELEASE_TARGET="$ACTIVE_RELEASE_DIR"',
                'ROLLBACK_ACTIVE_IMAGE_OVERRIDE="$ACTIVE_IMAGE_OVERRIDE"',
                '[[ "$FAIL_AT" != later ]] || false',
                "ROLLBACK_ARMED=0",
                "trap - ERR EXIT HUP INT TERM",
                'rm -f "$ROLLBACK_ENV_FILE" "$ROLLBACK_SPEC_ARCHIVE"',
            )
        )
        rollout_env = _csv_host_test_environment(
            deploy_dir, release_root, active, live_env, candidates
        )
        rollout_env.update(
            {
                "HOME": str(test_home),
                "TMPDIR": str(test_tmp),
                "PATH": f"{binary_dir}:{os.environ['PATH']}",
                "FAIL_AT": fail_at,
                "TEST_CSV_SYNC_LOG": str(sync_log),
            }
        )
        for inherited_shell_key in ("BASH_ENV", "CDPATH", "ENV", "SHELLOPTS"):
            rollout_env.pop(inherited_shell_key, None)
        return subprocess.run(
            [bash, "-c", harness],
            check=False,
            capture_output=True,
            text=True,
            env=rollout_env,
        )

    def assert_base_specs(error: str = "") -> None:
        for relative, (content, mode) in base_specs.items():
            target = deploy_dir / relative
            assert target.read_bytes() == content, error
            assert stat.S_IMODE(target.stat().st_mode) == mode, error
        for relative in spec_files:
            if relative not in base_specs:
                target = deploy_dir / relative
                assert not target.exists() and not target.is_symlink(), error

    def assert_no_spec_transaction_residue(error: str = "") -> None:
        assert not rollback_env.exists(), error
        assert not rollback_archive.exists()
        assert list(deploy_dir.glob(".deploy-spec.snapshot.*")) == []
        assert list(deploy_dir.glob(".deploy-spec.restore.*")) == []
        assert list(deploy_dir.glob(".deploy-spec.rollback.*.tar")) == []

    snapshot_failure = run_rollout("snapshot", archive_sha)
    assert snapshot_failure.returncode == 91, snapshot_failure.stderr
    assert active.resolve() == legacy.resolve()
    assert_base_specs()
    assert_no_spec_transaction_residue(snapshot_failure.stderr)

    activation_failure = run_rollout("activation", archive_sha)
    assert activation_failure.returncode != 0
    assert active.resolve() == legacy.resolve()
    assert_base_specs(activation_failure.stderr)
    assert_no_spec_transaction_residue(activation_failure.stderr)

    bootstrap_failure = run_rollout("bootstrap", "0" * 64)
    assert bootstrap_failure.returncode != 0
    assert active.resolve() == legacy.resolve()
    assert not (candidates / candidate_id).exists()
    assert list(release_root.glob("data-*")) == []
    assert_base_specs()
    assert_no_spec_transaction_residue()

    repeated_id, repeated_contract, repeated_archive = create_candidate()
    assert (repeated_id, repeated_contract) == (candidate_id, data_contract)
    later_failure = run_rollout("later", repeated_archive)
    assert later_failure.returncode != 0
    bridged = active.resolve()
    assert bridged != legacy.resolve(), later_failure.stderr
    assert (bridged / "data" / "boards.csv").read_bytes() == b"slug\nB\n"
    bridged_env = (bridged / "environment.env").read_text(encoding="utf-8")
    assert f"CRAWLER_IMAGE_REF={identity['crawler_ref']}\n" in bridged_env
    assert f"JOBSEEK_RUNTIME_CONTRACT_SHA256={identity['runtime_contract']}\n" in bridged_env
    assert_base_specs()
    assert_no_spec_transaction_residue()

    repeated_id, repeated_contract, repeated_archive = create_candidate()
    assert (repeated_id, repeated_contract) == (candidate_id, data_contract)
    retry = run_rollout("none", repeated_archive)
    assert retry.returncode == 0, retry.stderr
    assert active.resolve() == bridged
    assert not (candidates / candidate_id).exists()
    assert (deploy_dir / "scripts/verify-crawler-release-bridge.py").read_bytes() == (
        BRIDGE_VERIFIER.read_bytes()
    )
    assert_no_spec_transaction_residue()


def test_deploy_brackets_service_pause_with_validated_maintenance_provenance() -> None:
    script = DEPLOY_SH.read_text()
    workflow = DEPLOY_WORKFLOW.read_text()

    marker_start = script.index("\nstart_maintenance_window\n")
    quiesce = script.index("\nstop_crawler_services 60")
    ready = script.index("\nwait_for_core_services\n")
    marker_stop = script.index("\nstop_maintenance_window\n", ready)

    assert marker_start < quiesce < ready < marker_stop
    assert "JOBSEEK_DEPLOY_REVISION" in workflow
    assert "JOBSEEK_DEPLOY_REVISION: ${{ github.sha }}" in workflow
    for label in (
        "com.docker.compose.project=${COMPOSE_PROJECT_NAME}",
        "com.docker.compose.oneoff=True",
        "jobseek.maintenance.operation=${MAINTENANCE_OPERATION}",
        "jobseek.maintenance.issue=${MAINTENANCE_ISSUE}",
        "jobseek.maintenance.revision=${JOBSEEK_DEPLOY_REVISION}",
        "jobseek.maintenance.budget-seconds=${MAINTENANCE_BUDGET_SECONDS}",
    ):
        assert label in script
    for service in (
        "maintenance-window",
        "deploy-alloy-state",
        "deploy-migrate",
        "deploy-setup-typesense",
        "deploy-sync",
        "deploy-nw-provider-cutover",
    ):
        assert f"com.docker.compose.service={service}" in script
    assert '--label "com.docker.compose.service=${operation_label}"' in script


def test_deploy_blocks_compose_oneoffs_before_touching_services() -> None:
    script = DEPLOY_SH.read_text()

    oneoff_guard = script.index("\nensure_no_running_compose_oneoffs\n")
    typesense_guard = script.index("\nensure_no_running_typesense_maintenance\n")
    reconciliation_guard = script.index("\nensure_reconciliation_wrapper_compatible\n")
    postgres_guard = script.index("\nrun_native_postgresql_preflight\n")
    activation = script.index("\nactivate_staged_deploy_specs\n")
    legacy_stop = script.index('docker stop --time=60 "${legacy_containers[@]}"')
    env_write = script.index('cat > "$ENV_FILE"')
    pull = script.index("\npull_deploy_images\n")
    quiesce = script.index("\nstop_crawler_services 60")

    assert (
        oneoff_guard
        < typesense_guard
        < reconciliation_guard
        < postgres_guard
        < activation
        < legacy_stop
        < env_write
        < pull
        < quiesce
    )


def test_deploy_rolls_back_env_and_compose_as_one_contract() -> None:
    script = DEPLOY_SH.read_text()
    workflow = DEPLOY_WORKFLOW.read_text()
    rollback = (
        DEPLOY_HELPERS_SH.read_text()
        + "\n"
        + script[script.index("rollback_deploy() {") : script.index("arm_deploy_rollback() {")]
    )

    assert "docker-compose.yml" in script.partition("DEPLOY_SPEC_FILES=(")[2].partition(")")[0]
    assert 'env -i "$NATIVE_DEPLOY_TOOLS" spec-pack' in script
    assert 'env -i "$NATIVE_DEPLOY_TOOLS" spec-unpack' in script
    assert "DEPLOY_SPEC_PRESENCE_FORMAT_VERSION=1" in script
    assert "extract_verified_deploy_spec_snapshot" in script
    assert "remove_previously_absent_deploy_specs" in rollback
    assert 'install -m 0644 "$ACTIVE_COMPOSE_SNAPSHOT"' in script
    assert "ACTIVE_RELEASE_POINTER" in script
    assert "ACTIVE_RELEASE_MANIFEST" in script
    assert 'install -m 0600 "$ACTIVE_ENV_SNAPSHOT" "$ROLLBACK_ENV_FILE"' in script
    quiesce = rollback.index(
        "stop_crawler_services 60 worker-1 worker-2 worker-3 browser-1 "
        "ordinary-go lease-reaper exporter drain"
    )
    assert 'activate_release_generation "$ROLLBACK_ACTIVE_RELEASE_TARGET"' in script
    release_restore = rollback.index(
        'activate_release_generation "$ROLLBACK_ACTIVE_RELEASE_TARGET"'
    )
    release_rehydrate = rollback.index("verify_active_deploy_snapshot", release_restore)
    env_restore = rollback.index('mv "$ROLLBACK_ENV_FILE" "$ENV_FILE"')
    spec_restore = rollback.index("restore_previous_deploy_specs")
    contract = rollback.index("configure_rollback_compose_contract")
    config_sync = rollback.index("rollback_sync_previous_config")
    old_stack_start = rollback.index('rollback_compose up -d "${rollback_stack_services[@]}"')
    health = rollback.index("wait_for_rollback_core_services")
    assert (
        quiesce
        < release_restore
        < release_rehydrate
        < env_restore
        < spec_restore
        < contract
        < config_sync
        < old_stack_start
        < health
    )
    assert "|| true" not in rollback
    assert "rollback failed with status" in rollback
    assert "if ((env_restore_complete && spec_restore_complete)); then" in rollback
    assert (
        "if ((quiesce_complete && release_restore_complete && env_restore_complete && "
        "spec_restore_complete && bounded_contract_persisted)); then" in rollback
    )
    assert (
        "spec_restore_complete && bounded_contract_persisted && "
        "config_restore_complete)); then" in rollback
    )
    rollback_sync = script[
        script.index("rollback_sync_previous_config() {") : script.index(
            "rollback_compose_service_ready() {"
        )
    ]
    assert 'read_exact_release_value "$ENV_FILE" CRAWLER_IMAGE_REF' in rollback_sync
    assert 'previous_native_maintenance "$ROLLBACK_ACTIVE_RELEASE_TARGET" sync' in rollback_sync
    assert "0 native &&" in rollback_sync
    assert script.index("FORWARD_SYNC_STARTED=1") < script.index(
        '"${forward_sync_command[@]}"', script.index("FORWARD_SYNC_STARTED=1")
    )
    assert "local services=(redis worker-1 worker-2 worker-3 browser-1 exporter drain alloy)" in (
        script
    )
    assert 'compose_args=(-f "$DEPLOY_DIR/docker-compose.yml")' in script
    assert 'compose_args+=(-f "$ROLLBACK_ACTIVE_IMAGE_OVERRIDE")' in script
    assert 'compose_args+=(-f "$ROLLBACK_POOL_OVERRIDE")' in script
    assert ROLLBACK_POOL_OVERRIDE.exists()
    assert "apps/crawler/rollback-pool-budget.override.yml" in workflow
    assert "target: /home/deploy/incoming/" in workflow
    assert "script: bash /home/deploy/incoming/deploy.sh" in workflow
    assert "target: /home/deploy/\n" not in workflow


@pytest.mark.usefixtures("bind_native_deployment_fixture")
@pytest.mark.parametrize(
    ("maintenance_backend", "runtime_backend"),
    [("native", "go"), ("native", "legacy"), ("legacy", "legacy")],
)
@pytest.mark.parametrize("image_owner", ["colophon-group", "other-owner"])
def test_previous_config_restore_requires_go_and_never_passes_legacy_web_secret(
    tmp_path: Path,
    maintenance_backend: str,
    runtime_backend: str,
    image_owner: str,
) -> None:
    script = DEPLOY_SH.read_text()
    read_exact = script[
        script.index("read_exact_release_value() {") : script.index(
            "verify_runtime_contract_pair() {"
        )
    ]
    rollback_sync = script[
        script.index("rollback_sync_previous_config() {") : script.index(
            "rollback_compose_service_ready() {"
        )
    ]
    env_file = tmp_path / ".env"
    log = tmp_path / "calls.log"
    data_snapshot = tmp_path / "committed-b"
    data_snapshot.mkdir()
    (data_snapshot / "boards.csv").write_text("slug\nB\n", encoding="utf-8")
    bash = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").exists() else "bash"
    harness = "\n".join(
        (
            "set -u",
            'OWNER="colophon-group"',
            'ENV_FILE="$TEST_ENV_FILE"',
            'ROLLBACK_SYNC_WEB_DATABASE_URL=""',
            'ACTIVE_RELEASE_FORMAT="3"',
            'ROLLBACK_ACTIVE_RELEASE_TARGET="$TEST_DATA_SNAPSHOT"',
            'ACTIVE_DATA_SNAPSHOT="$TEST_DATA_SNAPSHOT"',
            'ACTIVE_DATA_FILES_MANIFEST="$TEST_DATA_MANIFEST"',
            "verify_exact_csv_tree() { return 0; }",
            read_exact,
            'crawler_image_maintenance_backend() { printf "%s\\n" "$TEST_BACKEND"; }',
            'crawler_image_runtime_backend() { printf "%s\\n" "$TEST_RUNTIME_BACKEND"; }',
            rollback_sync,
            "previous_native_maintenance() {",
            '  test "$ROLLBACK_SYNC_WEB_DATABASE_URL" = "$EXPECTED_WEB_DATABASE_URL"',
            '  printf \'%s\\n\' "$*" >>"$TEST_LOG"',
            '  return "$COMPOSE_STATUS"',
            "}",
            "repair_umantis_identity_cutover() {",
            '  printf \'%s\\n\' "$*" >>"$TEST_LOG"',
            '  return "$REPAIR_STATUS"',
            "}",
            "repair_worker_route_cutover() { :; }",
            'drain_expired_worker_leases() { return "${REAP_STATUS:-0}"; }',
            "rollback_sync_previous_config",
            "status=$?",
            'test -z "$ROLLBACK_SYNC_WEB_DATABASE_URL"',
            'printf \'status=%s\\n\' "$status" >>"$TEST_LOG"',
            "exit 0",
        )
    )

    image_line = f"CRAWLER_IMAGE_REF=ghcr.io/{image_owner}/jobseek-crawler@sha256:{'a' * 64}\n"
    env_file.write_text(image_line + "WEB_DATABASE_URL=postgresql://must-not-forward\n")
    for reap_status, compose_status, repair_status, expected_status in (
        (0, 0, 0, 0),
        (0, 9, 0, 9),
        (0, 0, 7, 7),
        (23, 0, 0, 23),
    ):
        log.write_text("")
        result = subprocess.run(
            [bash, "-c", harness],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "COMPOSE_STATUS": str(compose_status),
                "TEST_BACKEND": maintenance_backend,
                "TEST_RUNTIME_BACKEND": runtime_backend,
                "REPAIR_STATUS": str(repair_status),
                "EXPECTED_WEB_DATABASE_URL": "",
                "REAP_STATUS": str(reap_status),
                "TEST_ENV_FILE": str(env_file),
                "TEST_LOG": str(log),
                "TEST_DATA_SNAPSHOT": str(data_snapshot),
                "TEST_DATA_MANIFEST": str(tmp_path / "data-files.sha256"),
            },
        )
        assert result.returncode == 0, result.stderr
        calls = log.read_text().splitlines()
        if image_owner != "colophon-group":
            assert calls == ["status=1"]
            assert "image identity is invalid" in result.stderr
            continue
        if maintenance_backend != "native" or runtime_backend != "go":
            assert calls == ["status=1"]
            assert "immutable native Go release" in result.stderr
            continue
        if reap_status:
            assert calls == [f"status={reap_status}"]
            continue
        assert calls[0] == f"{data_snapshot} sync"
        if compose_status == 0:
            assert calls[1] == "rollback-umantis-identity-cutover 0 native"
        assert calls[-1] == f"status={expected_status}"
        assert "WEB_DATABASE_URL" not in " ".join(calls)
        assert "postgresql://must-not-forward" not in result.stdout + result.stderr


def test_deploy_publishes_exact_success_marker_only_after_commit() -> None:
    script = DEPLOY_SH.read_text()
    workflow = DEPLOY_WORKFLOW.read_text()
    prepare = script.index('"CRAWLER_IMAGE_TAG=$IMAGE_TAG"')
    health = script.index("\nwait_for_core_services\n")
    disarm = script.index("\ndisarm_deploy_rollback\n")
    publish = script.index('publish_active_deploy_release \\\n  "$deploy_success_temporary"')

    assert health < prepare < publish < disarm
    assert '"CRAWLER_IMAGE_REF=$CRAWLER_IMAGE_REF"' in script
    assert '"BROWSER_IMAGE_REF=$BROWSER_IMAGE_REF"' in script
    assert "SHIM_IMAGE_REF" not in script
    assert '"JOBSEEK_RUNTIME_CONTRACT_SHA256=$JOBSEEK_RUNTIME_CONTRACT_SHA256"' in script
    assert "verify_runtime_contract_pair" in script
    assert (
        "JOBSEEK_RUNTIME_CONTRACT_SHA256: ${{ needs.build.outputs.runtime_contract_sha256 }}"
        in (workflow)
    )
    assert 'ACTIVE_RELEASE_POINTER="$DEPLOY_DIR/.crawler-active-release"' in script
    assert "RELEASE_FORMAT_VERSION=3" in script
    assert '"DATA_FILES_SHA256=$data_files_digest"' in script
    assert '"DATA_CONTRACT_SHA256=$data_files_digest"' in script
    assert '"$data_files_digest" == "$JOBSEEK_DATA_CONTRACT_SHA256"' in script
    assert '"DATA_REVISION=$JOBSEEK_DEPLOY_REVISION"' in script
    assert '-v "$FORWARD_DATA_SNAPSHOT:/app/data:ro"' in script
    assert (
        "JOBSEEK_DATA_CONTRACT_SHA256: ${{ needs.build.outputs.data_contract_sha256 }}" in workflow
    )
    assert '[[ -d "$ACTIVE_RELEASE_ROOT" && ! -L "$ACTIVE_RELEASE_ROOT" ]]' in script
    assert 'env -i "$NATIVE_DEPLOY_TOOLS" release-activate' in script


def test_release_generation_root_is_durable_before_pointer_publication() -> None:
    crawler = DEPLOY_SH.read_text()
    publish = crawler[
        crawler.index("publish_active_deploy_release() {") : crawler.index(
            "snapshot_active_deploy_specs() {"
        )
    ]
    generation_sync = publish.index('env -i "$NATIVE_DEPLOY_TOOLS" release-fsync "$generation"')
    pointer_publish = publish.index('activate_release_generation "$generation"')
    assert generation_sync < pointer_publish
    assert not MURMUR_DEPLOY_WORKFLOW.exists()


@pytest.mark.usefixtures("bind_native_deployment_fixture")
def test_deploy_signal_and_error_restore_previous_contract_once(tmp_path: Path) -> None:
    script = DEPLOY_SH.read_text()
    restore = script[
        script.index("extract_verified_deploy_spec_snapshot() {") : script.index(
            "reconciliation_wrapper_is_compatible() {"
        )
    ]
    rollback_support = script[
        script.index("configure_rollback_compose_contract() {") : script.index(
            "rollback_deploy() {"
        )
    ]
    rollback = (
        DEPLOY_HELPERS_SH.read_text()
        + "\n"
        + script[script.index("rollback_deploy() {") : script.index("arm_deploy_rollback() {")]
    )
    arm = script[
        script.index("arm_deploy_rollback() {") : script.index("disarm_deploy_rollback() {")
    ]
    harness = "\n".join(
        (
            "set -Eeuo pipefail",
            'DEPLOY_DIR="$TEST_DEPLOY_DIR"',
            'ENV_FILE="$DEPLOY_DIR/.env"',
            'ROLLBACK_ENV_FILE="$DEPLOY_DIR/.env.rollback"',
            'ROLLBACK_SPEC_ARCHIVE="$DEPLOY_DIR/.deploy-spec.rollback.tar"',
            f'ROLLBACK_SPEC_PRESENCE_NAME="{DEPLOY_SPEC_PRESENCE_NAME}"',
            "DEPLOY_SPEC_FILES=(docker-compose.yml)",
            'ROLLBACK_POOL_OVERRIDE="$DEPLOY_DIR/.crawler-rollback-pool-budget.override.yml"',
            'ACTIVE_RELEASE_POINTER="$DEPLOY_DIR/.crawler-active-release"',
            'ROLLBACK_ACTIVE_RELEASE_TARGET="$DEPLOY_DIR/old-release"',
            'ROLLBACK_ACTIVE_IMAGE_OVERRIDE=""',
            "ENV_FILE_WAS_PRESENT=1",
            "ROLLBACK_ARMED=0",
            "ROLLBACK_RUNNING=0",
            'COMPOSE_PROJECT_NAME="deploy"',
            'STAGED_BRIDGE_VERIFIER=""',
            'MAINTENANCE_MARKER_NAME="test-marker"',
            "stop_maintenance_window() {",
            "  printf 'maintenance-stop\\n' >>\"$TEST_LOG\"",
            "}",
            "wait_for_core_services() {",
            "  printf 'rollback-ready\\n' >>\"$TEST_LOG\"",
            "}",
            "activate_release_generation() {",
            "  printf 'release-restore\\n' >>\"$TEST_LOG\"",
            "}",
            "verify_active_deploy_snapshot() {",
            "  printf 'release-verify\\n' >>\"$TEST_LOG\"",
            "}",
            "publish_legacy_success_marker() {",
            "  printf 'legacy-publish\\n' >>\"$TEST_LOG\"",
            "}",
            restore,
            (REPO_ROOT / "apps/crawler/scripts/native-deploy-tools.sh").read_text(),
            rollback_support,
            rollback,
            arm,
            "wait_for_rollback_core_services() {",
            "  printf 'health-gate\\n' >>\"$TEST_LOG\"",
            "}",
            "arm_deploy_rollback",
            "printf 'CRAWLER_IMAGE_TAG=failed-tag\\n' >\"$ENV_FILE\"",
            "printf 'new-compose\\n' >\"$DEPLOY_DIR/docker-compose.yml\"",
            'if [[ "$1" == signal ]]; then',
            '  kill -HUP "$$"',
            "else",
            "  false",
            "fi",
            "exit 99",
        )
    )

    for mode, expected_status in (
        ("signal", 129),
        ("error", 1),
        ("restart-failure", 1),
    ):
        deploy_dir = tmp_path / mode
        deploy_dir.mkdir()
        env_file = deploy_dir / ".env"
        rollback_env = deploy_dir / ".env.rollback"
        compose = deploy_dir / "docker-compose.yml"
        rollback_override = deploy_dir / ".crawler-rollback-pool-budget.override.yml"
        archive = deploy_dir / ".deploy-spec.rollback.tar"
        log = deploy_dir / "rollback.log"
        env_file.write_text("CRAWLER_IMAGE_TAG=failed-tag\n", encoding="utf-8")
        rollback_env.write_text("CRAWLER_IMAGE_TAG=old-tag\n", encoding="utf-8")
        compose.write_text("new-compose\n", encoding="utf-8")
        rollback_override.write_text("bounded-override\n", encoding="utf-8")
        previous_compose = deploy_dir / "previous-compose.yml"
        previous_compose.write_text("old-compose\n", encoding="utf-8")
        _create_deploy_spec_rollback_archive(
            archive,
            {"docker-compose.yml": (previous_compose.read_bytes(), 0o644)},
        )
        binary_dir = deploy_dir / "bin"
        binary_dir.mkdir()
        _install_release_verifier_tools(binary_dir)
        _write_executable(
            binary_dir / "docker",
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'if [[ "$1" == ps ]]; then '
            f'printf "%s browser-1\\n" "{"a" * 64}"; exit 0; fi\n'
            'if [[ "$1" == stop ]]; then printf "compose-stop\\n" >>"$TEST_LOG"; exit 0; fi\n'
            'if [[ " $* " == *" config --services "* ]]; then exit 0; fi\n'
            'action=""\n'
            'for arg in "$@"; do\n'
            '  if [[ "$arg" == stop || "$arg" == up ]]; then action="$arg"; fi\n'
            "done\n"
            'env_file="$3"\n'
            'deploy_dir="$(dirname "$env_file")"\n'
            'log="$deploy_dir/rollback.log"\n'
            'if [[ "$action" == stop ]]; then\n'
            "  printf 'compose-stop\\n' >>\"$log\"\n"
            "  exit 0\n"
            "fi\n"
            '[[ "$action" == up ]]\n'
            "printf 'compose-up\\n' >>\"$log\"\n"
            'printf \'process-tag=%s\\n\' "${CRAWLER_IMAGE_TAG:-unset}" >>"$log"\n'
            'tag="$(sed -n \'s/^CRAWLER_IMAGE_TAG=//p\' "$env_file")"\n'
            'printf \'env-tag=%s\\n\' "$tag" >>"$log"\n'
            'printf \'compose=%s\\n\' "$(cat "$deploy_dir/docker-compose.yml")" >>"$log"\n'
            '[[ ! -e "$deploy_dir/fail-restart" ]]\n',
        )
        if mode == "restart-failure":
            (deploy_dir / "fail-restart").touch()

        result = subprocess.run(
            ["bash", "-c", harness, "deploy-rollback-test", mode],
            check=False,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "CRAWLER_IMAGE_TAG": "failed-tag",
                "PATH": f"{binary_dir}:{os.environ['PATH']}",
                "TEST_DEPLOY_DIR": str(deploy_dir),
                "TEST_LOG": str(log),
            },
        )

        assert result.returncode == expected_status, result.stderr
        assert env_file.read_text(encoding="utf-8") == (
            f"CRAWLER_IMAGE_TAG=old-tag\nCOMPOSE_FILE={compose}:{rollback_override}\n"
        )
        assert compose.read_text(encoding="utf-8") == "old-compose\n"
        events = log.read_text(encoding="utf-8").splitlines()
        expected_events = [
            "compose-stop",
            "release-restore",
            "release-verify",
            "compose-up",
            "process-tag=unset",
            "env-tag=old-tag",
            "compose=old-compose",
        ]
        if mode != "restart-failure":
            expected_events.extend(("health-gate", "release-verify", "legacy-publish"))
        expected_events.append("maintenance-stop")
        assert events == expected_events
        if mode == "restart-failure":
            assert "retaining the last verified crawler snapshot" in result.stderr


@pytest.mark.usefixtures("bind_native_deployment_fixture")
def test_rollback_propagates_quiesce_start_and_health_failures(tmp_path: Path) -> None:
    script = DEPLOY_SH.read_text()
    metadata_bin = tmp_path / "metadata-bin"
    metadata_bin.mkdir()
    _write_executable(
        metadata_bin / "docker",
        "#!/bin/sh\n"
        'case " $* " in *" config --services "*) printf "worker-2\\n";; *) exit 99;; esac\n',
    )
    configure = script[
        script.index("configure_rollback_compose_contract() {") : script.index(
            "rollback_compose() {"
        )
    ]
    rollback = (
        DEPLOY_HELPERS_SH.read_text()
        + "\n"
        + script[script.index("rollback_deploy() {") : script.index("arm_deploy_rollback() {")]
    )
    harness = "\n".join(
        (
            "set -u",
            'DEPLOY_DIR="$TEST_DEPLOY_DIR"',
            'ENV_FILE="$DEPLOY_DIR/.env"',
            'ROLLBACK_ENV_FILE="$DEPLOY_DIR/.env.rollback"',
            'ROLLBACK_POOL_OVERRIDE="$DEPLOY_DIR/.crawler-rollback-pool-budget.override.yml"',
            'ROLLBACK_ACTIVE_RELEASE_TARGET="$DEPLOY_DIR/old-release"',
            'ROLLBACK_ACTIVE_IMAGE_OVERRIDE=""',
            "ENV_FILE_WAS_PRESENT=1",
            "ROLLBACK_ARMED=1",
            "ROLLBACK_RUNNING=0",
            'COMPOSE_PROJECT_NAME="deploy"',
            'STAGED_BRIDGE_VERIFIER=""',
            "docker() {",
            "  printf 'quiesce\\n' >>\"$TEST_LOG\"",
            '  return "$STOP_STATUS"',
            "}",
            "restore_previous_deploy_specs() {",
            "  printf 'restore-specs\\n' >>\"$TEST_LOG\"",
            "}",
            "remove_previously_absent_deploy_specs() { :; }",
            "activate_release_generation() {",
            "  printf 'release-restore\\n' >>\"$TEST_LOG\"",
            "}",
            "verify_active_deploy_snapshot() {",
            "  printf 'release-verify\\n' >>\"$TEST_LOG\"",
            "}",
            "publish_legacy_success_marker() {",
            "  printf 'legacy-publish\\n' >>\"$TEST_LOG\"",
            "}",
            configure,
            "candidate_compose_defines_service() { return 1; }",
            'candidate_compose() { docker "$@"; }',
            "rollback_compose_defines_service() { return 1; }",
            "rollback_compose() {",
            "  printf 'compose-start\\n' >>\"$TEST_LOG\"",
            '  return "$START_STATUS"',
            "}",
            "wait_for_rollback_core_services() {",
            "  printf 'health-gate\\n' >>\"$TEST_LOG\"",
            '  return "$HEALTH_STATUS"',
            "}",
            "stop_maintenance_window() {",
            "  printf 'maintenance-stop\\n' >>\"$TEST_LOG\"",
            "}",
            rollback,
            "rollback_deploy 23",
        )
    )

    cases = (
        (
            5,
            0,
            0,
            [
                "quiesce",
                "release-restore",
                "release-verify",
                "restore-specs",
                "maintenance-stop",
            ],
        ),
        (
            0,
            6,
            0,
            [
                "quiesce",
                "release-restore",
                "release-verify",
                "restore-specs",
                "compose-start",
                "maintenance-stop",
            ],
        ),
        (
            0,
            0,
            7,
            [
                "quiesce",
                "release-restore",
                "release-verify",
                "restore-specs",
                "compose-start",
                "health-gate",
                "maintenance-stop",
            ],
        ),
    )
    for index, (stop_status, start_status, health_status, expected_events) in enumerate(cases):
        case_dir = tmp_path / str(index)
        case_dir.mkdir()
        (case_dir / ".env").write_text("failed\n", encoding="utf-8")
        (case_dir / ".env.rollback").write_text("restored\n", encoding="utf-8")
        compose = case_dir / "docker-compose.yml"
        compose.write_text("old-compose\n", encoding="utf-8")
        rollback_override = case_dir / ".crawler-rollback-pool-budget.override.yml"
        rollback_override.write_text("bounded-override\n", encoding="utf-8")
        log = case_dir / "events.log"
        result = subprocess.run(
            ["bash", "-c", harness],
            check=False,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PATH": f"{metadata_bin}:{os.environ['PATH']}",
                "TEST_DEPLOY_DIR": str(case_dir),
                "TEST_LOG": str(log),
                "STOP_STATUS": str(stop_status),
                "START_STATUS": str(start_status),
                "HEALTH_STATUS": str(health_status),
            },
        )

        expected_status = stop_status or start_status or health_status
        assert result.returncode == expected_status, result.stderr
        assert f"rollback failed with status {expected_status}" in result.stderr
        assert ("bounded old-stack contract persisted but restart skipped" in result.stderr) == (
            stop_status != 0
        )
        assert (case_dir / ".env").read_text(encoding="utf-8") == (
            f"restored\nCOMPOSE_FILE={compose}:{rollback_override}\n"
        )
        assert log.read_text(encoding="utf-8").splitlines() == expected_events


@pytest.mark.usefixtures("bind_native_deployment_fixture")
def test_setup_typesense_failure_repairs_migrated_identity_before_old_restart(
    tmp_path: Path,
) -> None:
    script = DEPLOY_SH.read_text()
    metadata_bin = tmp_path / "metadata-bin"
    metadata_bin.mkdir()
    _write_executable(
        metadata_bin / "docker",
        "#!/bin/sh\n"
        'case " $* " in *" config --services "*) printf "worker-2\\n";; *) exit 99;; esac\n',
    )
    configure = script[
        script.index("configure_rollback_compose_contract() {") : script.index(
            "rollback_compose() {"
        )
    ]
    rollback = (
        DEPLOY_HELPERS_SH.read_text()
        + "\n"
        + script[script.index("rollback_deploy() {") : script.index("arm_deploy_rollback() {")]
    )
    harness = "\n".join(
        (
            "set -u",
            'DEPLOY_DIR="$TEST_DEPLOY_DIR"',
            'ENV_FILE="$DEPLOY_DIR/.env"',
            'ROLLBACK_ENV_FILE="$DEPLOY_DIR/.env.rollback"',
            'ROLLBACK_SPEC_ARCHIVE="$DEPLOY_DIR/.deploy-spec.rollback.tar"',
            'ROLLBACK_POOL_OVERRIDE="$DEPLOY_DIR/.crawler-rollback-pool-budget.override.yml"',
            'ROLLBACK_ACTIVE_RELEASE_TARGET="$DEPLOY_DIR/old-release"',
            'ROLLBACK_ACTIVE_IMAGE_OVERRIDE=""',
            "ENV_FILE_WAS_PRESENT=1",
            "ROLLBACK_ARMED=1",
            "ROLLBACK_RUNNING=0",
            "MIGRATION_CUTOVER_REACHED=1",
            "FORWARD_SYNC_STARTED=0",
            'COMPOSE_PROJECT_NAME="deploy"',
            'STAGED_BRIDGE_VERIFIER=""',
            "docker() {",
            "  printf 'quiesce\\n' >>\"$TEST_LOG\"",
            "}",
            "restore_previous_deploy_specs() {",
            "  printf 'restore-specs\\n' >>\"$TEST_LOG\"",
            "}",
            "remove_previously_absent_deploy_specs() { :; }",
            "activate_release_generation() {",
            "  printf 'release-restore\\n' >>\"$TEST_LOG\"",
            "}",
            "verify_active_deploy_snapshot() {",
            "  printf 'release-verify\\n' >>\"$TEST_LOG\"",
            "}",
            "publish_legacy_success_marker() {",
            "  printf 'legacy-publish\\n' >>\"$TEST_LOG\"",
            "}",
            configure,
            "candidate_compose_defines_service() { return 1; }",
            'candidate_compose() { docker "$@"; }',
            "rollback_compose_defines_service() { return 1; }",
            "rollback_compose() {",
            "  printf 'compose-start\\n' >>\"$TEST_LOG\"",
            "}",
            "wait_for_rollback_core_services() {",
            "  printf 'health-gate\\n' >>\"$TEST_LOG\"",
            "}",
            "stop_maintenance_window() {",
            "  printf 'maintenance-stop\\n' >>\"$TEST_LOG\"",
            "}",
            rollback,
            "rollback_sync_previous_config() {",
            "  printf 'config-sync\\n' >>\"$TEST_LOG\"",
            '  return "$SYNC_STATUS"',
            "}",
            "setup_typesense() { return 42; }",
            "if setup_typesense; then exit 99; fi",
            "rollback_deploy 23",
        )
    )

    for sync_status in (0, 8):
        case_dir = tmp_path / str(sync_status)
        case_dir.mkdir()
        (case_dir / ".env").write_text("failed\n", encoding="utf-8")
        (case_dir / ".env.rollback").write_text("restored\n", encoding="utf-8")
        compose = case_dir / "docker-compose.yml"
        compose.write_text("old-compose\n", encoding="utf-8")
        rollback_override = case_dir / ".crawler-rollback-pool-budget.override.yml"
        rollback_override.write_text("bounded-override\n", encoding="utf-8")
        (case_dir / ".deploy-spec.rollback.tar").touch()
        log = case_dir / "events.log"

        result = subprocess.run(
            ["bash", "-c", harness],
            check=False,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PATH": f"{metadata_bin}:{os.environ['PATH']}",
                "TEST_DEPLOY_DIR": str(case_dir),
                "TEST_LOG": str(log),
                "SYNC_STATUS": str(sync_status),
            },
        )

        expected_status = 23 if sync_status == 0 else sync_status
        assert result.returncode == expected_status, result.stderr
        events = log.read_text(encoding="utf-8").splitlines()
        assert events[:5] == [
            "quiesce",
            "release-restore",
            "release-verify",
            "restore-specs",
            "config-sync",
        ]
        if sync_status == 0:
            assert events[5:] == [
                "compose-start",
                "health-gate",
                "release-verify",
                "legacy-publish",
                "maintenance-stop",
            ]
        else:
            assert events[5:] == ["maintenance-stop"]
            assert "old stack restart skipped" in result.stderr


@pytest.mark.usefixtures("bind_native_deployment_fixture")
def test_post_pointer_failure_rehydrates_old_release_before_config_rollback(
    tmp_path: Path,
) -> None:
    script = DEPLOY_SH.read_text()
    verification_helpers = script[
        script.index("verify_active_snapshot_file() {") : script.index(
            "\nwrite_exact_csv_manifest() {"
        )
    ]
    release_helpers = script[
        script.index("read_exact_release_value() {") : script.index(
            "\npublish_legacy_success_marker() {"
        )
    ]
    restore = script[
        script.index("extract_verified_deploy_spec_snapshot() {") : script.index(
            "\nreconciliation_wrapper_is_compatible() {"
        )
    ]
    rollback_support = script[
        script.index("configure_rollback_compose_contract() {") : script.index(
            "rollback_deploy() {"
        )
    ]
    rollback = (
        DEPLOY_HELPERS_SH.read_text()
        + "\n"
        + script[script.index("rollback_deploy() {") : script.index("arm_deploy_rollback() {")]
    )

    deploy_dir = tmp_path / "deploy"
    release_root = deploy_dir / "releases"
    release_root.mkdir(parents=True)
    binary_dir = deploy_dir / "bin"
    binary_dir.mkdir()
    _install_release_verifier_tools(binary_dir)
    _install_csv_host_docker(binary_dir)
    legacy_release, legacy_identity = _create_legacy_format2_release(
        release_root, "legacy.production", "b"
    )
    active_pointer = deploy_dir / ".crawler-active-release"
    active_pointer.symlink_to(legacy_release)
    live_env = deploy_dir / ".env"
    shutil.copyfile(legacy_release / "environment.env", live_env)
    live_env.chmod(0o600)
    candidates = deploy_dir / "candidates"
    candidates.mkdir()
    previous_data_revision = "c" * 40
    candidate_id, old_data_contract, archive_sha = _create_csv_candidate(
        candidates,
        previous_data_revision,
        73,
        1,
        {"boards.csv": b"slug\nB\n"},
        legacy_identity["runtime_contract"],
        [previous_data_revision, legacy_identity["source_revision"]],
    )
    bootstrap_env = _csv_host_test_environment(
        deploy_dir, release_root, active_pointer, live_env, candidates
    )
    bootstrap_env["PATH"] = f"{binary_dir}:{os.environ['PATH']}"
    bash = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").exists() else "bash"
    bootstrap = subprocess.run(
        [
            bash,
            str(CSV_SYNC_HOST),
            "--bootstrap-current",
            previous_data_revision,
            legacy_identity["runtime_contract"],
            old_data_contract,
            candidate_id,
            archive_sha,
        ],
        check=False,
        capture_output=True,
        text=True,
        env=bootstrap_env,
    )
    assert bootstrap.returncode == 0, bootstrap.stderr
    old_release = active_pointer.resolve()
    assert old_release != legacy_release.resolve()
    old_identity = {
        **legacy_identity,
        "data_contract": old_data_contract,
        "revision": previous_data_revision,
    }
    old_manifest = (old_release / "release.manifest").read_text(encoding="utf-8")
    assert "LEGACY_BRIDGE_FORMAT_VERSION=1\n" in old_manifest
    assert "LEGACY_BRIDGE_TRANSITIVE=0\n" in old_manifest

    # Model the new full release committing its pointer before a later deploy
    # gate fails. Rollback must select and rehydrate the bridged old release.
    new_release, new_identity = _create_full_deploy_v3_release(release_root, "release-new", "d")
    active_pointer.unlink()
    active_pointer.symlink_to(new_release)
    shutil.copyfile(new_release / "environment.env", live_env)
    live_env.chmod(0o600)
    rollback_env = deploy_dir / ".env.rollback"
    shutil.copyfile(old_release / "environment.env", rollback_env)
    rollback_env.chmod(0o600)
    live_compose = deploy_dir / "docker-compose.yml"
    shutil.copyfile(new_release / "docker-compose.yml", live_compose)
    rollback_archive = deploy_dir / ".deploy-spec.rollback.tar"
    _create_deploy_spec_rollback_archive(
        rollback_archive,
        {"docker-compose.yml": ((old_release / "docker-compose.yml").read_bytes(), 0o644)},
    )
    pool_override = deploy_dir / ".crawler-rollback-pool-budget.override.yml"
    pool_override.write_text("services: {}\n", encoding="utf-8")
    log = deploy_dir / "rollback.log"

    _install_release_verifier_tools(binary_dir)
    _write_executable(
        binary_dir / "docker",
        "#!/usr/bin/env python3\n"
        "from pathlib import Path\n"
        "import sys\n"
        f"log = Path({str(log)!r})\n"
        f"old_data = Path({str(old_release / 'data')!r})\n"
        f"new_data = Path({str(new_release / 'data')!r})\n"
        "args = sys.argv[1:]\n"
        "if args[:1] == ['ps'] and '--no-trunc' in args:\n"
        "    print('a' * 64 + ' browser-1'); sys.exit(0)\n"
        "if args[:1] == ['stop']:\n"
        "    with log.open('a') as output: output.write('stop\\n')\n"
        "    sys.exit(0)\n"
        "if args[:2] == ['image', 'inspect']:\n"
        "    assert args[-1].startswith('ghcr.io/colophon-group/jobseek-crawler@sha256:')\n"
        "    print('v1' if 'native-maintenance' in args[3] else ''); sys.exit(0)\n"
        "def env_value(key):\n"
        "    env_file = Path(args[args.index('--env-file') + 1])\n"
        "    values = [line.split('=', 1)[1] for line in env_file.read_text().splitlines() "
        "if line.startswith(f'{key}=')]\n"
        "    assert len(values) == 1, (key, values, args)\n"
        "    return values[0]\n"
        "revision = env_value('JOBSEEK_DEPLOY_REVISION')\n"
        "crawler_ref = env_value('CRAWLER_IMAGE_REF')\n"
        "runtime = env_value('JOBSEEK_RUNTIME_CONTRACT_SHA256')\n"
        "marker = revision[0]\n"
        "assert crawler_ref.endswith(marker * 64), (crawler_ref, revision)\n"
        "assert runtime == marker * 64, (runtime, revision)\n"
        "if 'config' in args and '--images' in args:\n"
        "    with log.open('a') as output: output.write(f'verify:{marker}\\n')\n"
        "    print(crawler_ref)\n"
        "elif 'config' in args and '--services' in args:\n"
        "    print('redis\\nworker-1\\nworker-2\\nworker-3\\n'"
        " 'browser-1\\nexporter\\ndrain\\nalloy')\n"
        "elif 'stop' in args:\n"
        "    with log.open('a') as output: output.write('stop\\n')\n"
        "elif 'run' in args:\n"
        "    volume = args[args.index('-v') + 1].split(':', 1)[0]\n"
        "    assert Path(volume) == old_data, (volume, old_data, new_data)\n"
        "    assert Path(volume) != new_data\n"
        "    board = (Path(volume) / 'boards.csv').read_text().splitlines()[-1]\n"
        "    assert board == 'B', board\n"
        "    with log.open('a') as output: output.write(f'sync:{marker}:{board}\\n')\n"
        "elif 'up' in args:\n"
        "    with log.open('a') as output: output.write(f'up:{marker}\\n')\n"
        "else:\n"
        "    raise AssertionError(args)\n",
    )

    harness = "\n".join(
        (
            "set -Eeuo pipefail",
            'OWNER="colophon-group"',
            f'BRIDGE_VERIFIER="{BRIDGE_VERIFIER}"',
            f'DEPLOY_DIR="{deploy_dir}"',
            f'ENV_FILE="{live_env}"',
            f'ACTIVE_RELEASE_ROOT="{release_root}"',
            f'ACTIVE_RELEASE_POINTER="{active_pointer}"',
            'ACTIVE_RELEASE_DIR=""',
            'ACTIVE_COMPOSE_SNAPSHOT=""',
            'ACTIVE_COMPOSE_SNAPSHOT_SHA256=""',
            'ACTIVE_ENV_SNAPSHOT=""',
            'ACTIVE_ENV_SNAPSHOT_SHA256=""',
            'ACTIVE_RELEASE_MANIFEST=""',
            'ACTIVE_RELEASE_FORMAT=""',
            'ACTIVE_IMAGE_OVERRIDE=""',
            'ACTIVE_DATA_SNAPSHOT=""',
            'ACTIVE_DATA_FILES_MANIFEST=""',
            'DEPLOY_SUCCESS_FILE=""',
            f'ROLLBACK_ENV_FILE="{rollback_env}"',
            f'ROLLBACK_SPEC_ARCHIVE="{rollback_archive}"',
            f'ROLLBACK_SPEC_PRESENCE_NAME="{DEPLOY_SPEC_PRESENCE_NAME}"',
            "DEPLOY_SPEC_FILES=(docker-compose.yml)",
            f'ROLLBACK_POOL_OVERRIDE="{pool_override}"',
            f'ROLLBACK_ACTIVE_RELEASE_TARGET="{old_release}"',
            'ROLLBACK_ACTIVE_IMAGE_OVERRIDE=""',
            'ROLLBACK_SYNC_WEB_DATABASE_URL=""',
            "ENV_FILE_WAS_PRESENT=1",
            "ROLLBACK_ARMED=1",
            "ROLLBACK_RUNNING=0",
            "FORWARD_SYNC_STARTED=1",
            'COMPOSE_PROJECT_NAME="deploy"',
            f'STAGED_BRIDGE_VERIFIER="{BRIDGE_VERIFIER}"',
            verification_helpers,
            release_helpers,
            restore,
            (REPO_ROOT / "apps/crawler/scripts/native-deploy-tools.sh").read_text(),
            rollback_support,
            rollback,
            "repair_umantis_identity_cutover() { :; }",
            "repair_worker_route_cutover() { :; }",
            "drain_expired_worker_leases() { return 0; }",
            "wait_for_rollback_core_services() { :; }",
            "publish_legacy_success_marker() { :; }",
            "stop_maintenance_window() { :; }",
            "verify_active_deploy_snapshot",
            f'test "$ACTIVE_RELEASE_DIR" = "{new_release}"',
            f'test "$ACTIVE_DATA_SNAPSHOT" = "{new_release / "data"}"',
            "rollback_deploy 23",
        )
    )
    result = subprocess.run(
        [bash, "-c", harness],
        check=False,
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{binary_dir}:{os.environ['PATH']}"},
    )

    assert result.returncode == 1, result.stderr
    assert "immutable native Go release" in result.stderr
    assert active_pointer.resolve() == old_release.resolve()
    assert old_identity["data_contract"] != new_identity["data_contract"]
    active_manifest = (active_pointer.resolve() / "release.manifest").read_text(encoding="utf-8")
    assert f"DATA_CONTRACT_SHA256={old_identity['data_contract']}\n" in active_manifest
    assert f"DATA_REVISION={old_identity['revision']}\n" in active_manifest
    assert (
        (active_pointer.resolve() / "data" / "boards.csv")
        .read_text(encoding="utf-8")
        .endswith("B\n")
    )
    assert old_identity["crawler_ref"] in live_compose.read_text(encoding="utf-8")
    restored_env = live_env.read_text(encoding="utf-8")
    assert f"CRAWLER_IMAGE_REF={old_identity['crawler_ref']}\n" in restored_env
    assert f"JOBSEEK_RUNTIME_CONTRACT_SHA256={old_identity['runtime_contract']}\n" in (restored_env)
    assert new_identity["crawler_ref"] not in restored_env
    assert log.read_text(encoding="utf-8").splitlines() == [
        "verify:d",
        "stop",
        "verify:b",
    ]


@pytest.mark.usefixtures("bind_native_deployment_fixture")
def test_rollback_starts_only_core_and_preserves_legacy_murmur_evidence(
    tmp_path: Path,
) -> None:
    script = DEPLOY_SH.read_text()
    restore = script[
        script.index("extract_verified_deploy_spec_snapshot() {") : script.index(
            "reconciliation_wrapper_is_compatible() {"
        )
    ]
    rollback_support = script[
        script.index("configure_rollback_compose_contract() {") : script.index(
            "rollback_deploy() {"
        )
    ]
    rollback = (
        DEPLOY_HELPERS_SH.read_text()
        + "\n"
        + script[script.index("rollback_deploy() {") : script.index("arm_deploy_rollback() {")]
    )

    deploy_dir = tmp_path / "deploy"
    deploy_dir.mkdir()
    live_env = deploy_dir / ".env"
    rollback_env = deploy_dir / ".env.rollback"
    live_compose = deploy_dir / "docker-compose.yml"
    rollback_archive = deploy_dir / ".deploy-spec.rollback.tar"
    image_override = deploy_dir / "release-previous" / "rollback-images.override.yml"
    image_override.parent.mkdir()
    pool_override = deploy_dir / ".crawler-rollback-pool-budget.override.yml"
    log = deploy_dir / "rollback.log"

    crawler_ref = "ghcr.io/colophon-group/jobseek-crawler@sha256:" + "a" * 64
    browser_ref = "ghcr.io/colophon-group/jobseek-crawler-browser@sha256:" + "b" * 64
    promoted_shim_ref = "ghcr.io/colophon-group/jobseek-murmur-shim@sha256:" + "c" * 64
    redis_ref = "redis@sha256:" + "d" * 64
    alloy_ref = "grafana/alloy@sha256:" + "e" * 64
    rollback_env.write_text(
        "\n".join(
            (
                "OWNER=colophon-group",
                "CRAWLER_IMAGE_TAG=v1.2.3",
                f"CRAWLER_IMAGE_REF={crawler_ref}",
                f"BROWSER_IMAGE_REF={browser_ref}",
                f"SHIM_IMAGE_REF={promoted_shim_ref}",
                "MURMUR_TOKEN=rotated-token",
                "LOCAL_DATABASE_URL=postgresql://rotated-dsn",
                "",
            )
        ),
        encoding="utf-8",
    )
    live_env.write_text("failed-release\n", encoding="utf-8")
    live_compose.write_text("services:\n  worker-1:\n    image: failed:latest\n", encoding="utf-8")
    legacy_compose = deploy_dir / "legacy-compose.yml"
    legacy_compose.write_text(
        "services:\n"
        "  worker-1:\n"
        "    image: ghcr.io/colophon-group/jobseek-crawler:latest\n"
        "  murmur-shim:\n"
        "    image: ghcr.io/colophon-group/jobseek-murmur-shim:latest\n",
        encoding="utf-8",
    )
    _create_deploy_spec_rollback_archive(
        rollback_archive,
        {"docker-compose.yml": (legacy_compose.read_bytes(), 0o644)},
    )
    image_override.write_text(
        "services:\n"
        f"  redis:\n    image: {redis_ref}\n"
        f"  worker-1:\n    image: {crawler_ref}\n"
        f"  worker-2:\n    image: {crawler_ref}\n"
        f"  worker-3:\n    image: {crawler_ref}\n"
        f"  exporter:\n    image: {crawler_ref}\n"
        f"  drain:\n    image: {crawler_ref}\n"
        f"  browser-1:\n    image: {browser_ref}\n"
        f"  murmur-shim-runtime-init:\n    image: {crawler_ref}\n"
        f"  murmur-shim:\n    image: {promoted_shim_ref}\n"
        f"  alloy:\n    image: {alloy_ref}\n",
        encoding="utf-8",
    )
    pool_override.write_text("services: {}\n", encoding="utf-8")

    binary_dir = deploy_dir / "bin"
    binary_dir.mkdir()
    _install_release_verifier_tools(binary_dir)
    _write_executable(
        binary_dir / "docker",
        "#!/usr/bin/env python3\n"
        "from pathlib import Path\n"
        "import re\n"
        "import sys\n"
        f"log = Path({str(log)!r})\n"
        f"expected_compose = {str(live_compose)!r}\n"
        f"expected_images = {str(image_override)!r}\n"
        f"expected_pool = {str(pool_override)!r}\n"
        "args = sys.argv[1:]\n"
        "if args[:1] == ['ps'] and '--no-trunc' in args:\n"
        "    print('a' * 64 + ' browser-1'); sys.exit(0)\n"
        "if 'config' in args and '--services' in args:\n"
        "    print('redis\\nworker-1\\nworker-2\\nworker-3\\n'"
        " 'browser-1\\nexporter\\ndrain\\nalloy')\n"
        "    raise SystemExit(0)\n"
        "if 'stop' in args:\n"
        "    raise SystemExit(0)\n"
        "assert 'up' in args and '--remove-orphans' not in args, args\n"
        "assert args[args.index('-d') + 1:] == [\n"
        "    'redis', 'worker-1', 'worker-2', 'worker-3', 'browser-1',\n"
        "    'exporter', 'drain', 'alloy',\n"
        "], args\n"
        "compose_files = [args[index + 1] for index, value in enumerate(args) if value == '-f']\n"
        "assert compose_files == [\n"
        "    expected_compose, expected_images, expected_pool\n"
        "], compose_files\n"
        "env_file = args[args.index('--env-file') + 1]\n"
        "images = [\n"
        "    line.strip().split('image: ', 1)[1]\n"
        "    for line in Path(expected_images).read_text().splitlines()\n"
        "    if line.strip().startswith('image: ')\n"
        "]\n"
        "assert len(images) == 10\n"
        "assert all(re.search(r'@sha256:[0-9a-f]{64}$', image) for image in images)\n"
        "assert all('latest' not in image for image in images)\n"
        "assert 'MURMUR_TOKEN=rotated-token\\n' in Path(env_file).read_text()\n"
        "log.write_text(f'digest-override={expected_images}\\n')\n",
    )

    harness = "\n".join(
        (
            "set -Eeuo pipefail",
            f'DEPLOY_DIR="{deploy_dir}"',
            f'ENV_FILE="{live_env}"',
            f'ROLLBACK_ENV_FILE="{rollback_env}"',
            f'ROLLBACK_SPEC_ARCHIVE="{rollback_archive}"',
            f'ROLLBACK_SPEC_PRESENCE_NAME="{DEPLOY_SPEC_PRESENCE_NAME}"',
            "DEPLOY_SPEC_FILES=(docker-compose.yml)",
            f'ROLLBACK_POOL_OVERRIDE="{pool_override}"',
            f'ROLLBACK_ACTIVE_RELEASE_TARGET="{image_override.parent}"',
            f'ROLLBACK_ACTIVE_IMAGE_OVERRIDE="{image_override}"',
            "ENV_FILE_WAS_PRESENT=1",
            "ROLLBACK_ARMED=1",
            "ROLLBACK_RUNNING=0",
            'COMPOSE_PROJECT_NAME="deploy"',
            f'STAGED_BRIDGE_VERIFIER="{BRIDGE_VERIFIER}"',
            'MAINTENANCE_MARKER_NAME=""',
            "stop_maintenance_window() { :; }",
            "activate_release_generation() { :; }",
            "verify_active_deploy_snapshot() { :; }",
            "publish_legacy_success_marker() { :; }",
            restore,
            (REPO_ROOT / "apps/crawler/scripts/native-deploy-tools.sh").read_text(),
            rollback_support,
            rollback,
            "wait_for_rollback_core_services() { :; }",
            "rollback_deploy 23",
        )
    )
    result = subprocess.run(
        ["bash", "-c", harness],
        check=False,
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{binary_dir}:{os.environ['PATH']}"},
    )

    assert result.returncode == 23, result.stderr
    restored_env = live_env.read_text(encoding="utf-8")
    assert "MURMUR_TOKEN=rotated-token\n" in restored_env
    assert f"SHIM_IMAGE_REF={promoted_shim_ref}\n" in restored_env
    assert f"COMPOSE_FILE={live_compose}:{image_override}:{pool_override}\n" in restored_env
    assert log.read_text(encoding="utf-8").strip() == f"digest-override={image_override}"


def test_deploy_requires_exact_reconciliation_wrapper_before_activation() -> None:
    script = DEPLOY_SH.read_text()
    workflow = DEPLOY_WORKFLOW.read_text()

    guard = script.index("\nensure_reconciliation_wrapper_compatible\n")
    compose_preseed = script.index("\nverify_active_deploy_snapshot\n")
    rollback_cleanup = script.index(
        'rm -f "$ROLLBACK_ENV_FILE" "$ROLLBACK_SPEC_ARCHIVE"', compose_preseed
    )
    snapshot = script.index("\nif ! snapshot_active_deploy_specs; then\n")
    arm = script.index("\narm_deploy_rollback\n", snapshot)
    activation = script.index("\nactivate_staged_deploy_specs\n")
    bootstrap = script.index("\n  --bootstrap-current \\", activation)
    env_write = script.index('cat > "$ENV_FILE"')
    assert (
        guard
        < compose_preseed
        < rollback_cleanup
        < snapshot
        < arm
        < activation
        < bootstrap
        < env_write
    )
    assert "sha256sum /usr/local/sbin/jobseek-crawler-reconciliation" in script
    assert '--expected-wrapper-sha256 "$JOBSEEK_RECONCILIATION_WRAPPER_SHA256"' in script
    assert "systemctl is-enabled --quiet jobseek-crawler-reconciliation.timer" in script
    assert "systemctl is-active --quiet jobseek-crawler-reconciliation.timer" in script
    assert "RECONCILIATION_COMPAT_WAIT_SECONDS:-1200" in script
    assert "Derive reconciliation wrapper contract" in workflow
    assert "sha256sum deploy/reconciliation/run.sh" in workflow
    assert "JOBSEEK_RECONCILIATION_WRAPPER_SHA256" in workflow


@pytest.mark.usefixtures("bind_native_deployment_fixture")
def test_release_pointer_never_exposes_a_partially_prepared_generation(tmp_path: Path) -> None:
    script = DEPLOY_SH.read_text()
    activation = script[
        script.index("activate_release_generation() {") : script.index(
            "publish_legacy_success_marker() {"
        )
    ]
    release_root = tmp_path / "releases"
    release_root.mkdir()
    old = release_root / "old"
    new = release_root / "new"
    old.mkdir()
    new.mkdir()
    (old / "success.env").write_text("JOBSEEK_DEPLOY_REVISION=old\n", encoding="utf-8")
    # Model a process dying after writing only part of the candidate bundle.
    (new / "success.env").write_text("JOBSEEK_DEPLOY_REVISION=new\n", encoding="utf-8")
    active = tmp_path / ".crawler-active-release"
    active.symlink_to(old)
    assert (active / "success.env").read_text(encoding="utf-8").endswith("old\n")
    # Finishing the unreferenced directory cannot change what readers see;
    # only the final pointer replacement publishes the complete generation.
    for name in (
        "docker-compose.yml",
        "docker-compose.sha256",
        "environment.env",
        "environment.sha256",
        "release.manifest",
    ):
        (new / name).write_text(f"{name}\n", encoding="utf-8")

    harness = "\n".join(
        (
            "set -euo pipefail",
            'DEPLOY_DIR="$TEST_DEPLOY_DIR"',
            'ACTIVE_RELEASE_ROOT="$TEST_RELEASE_ROOT"',
            'ACTIVE_RELEASE_POINTER="$TEST_ACTIVE"',
            activation,
            'activate_release_generation "$TEST_NEW"',
        )
    )
    completed = subprocess.run(
        ["bash", "-c", harness],
        check=False,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "TEST_DEPLOY_DIR": str(tmp_path),
            "TEST_RELEASE_ROOT": str(release_root),
            "TEST_ACTIVE": str(active),
            "TEST_NEW": str(new),
        },
    )
    assert completed.returncode == 0, completed.stderr
    assert active.is_symlink()
    assert active.resolve() == new
    assert (active / "success.env").read_text(encoding="utf-8").endswith("new\n")


def test_operator_guidance_preserves_generation_and_credential_boundaries() -> None:
    agents = AGENTS_MD.read_text()
    reference = (REPO_ROOT / "docs/reference/crawler.md").read_text()
    for source in (agents, reference):
        assert "006-crawler-deploy-quiescence-and-rollback.md" in source
        assert "--env-file /home/deploy/.env" not in source
        assert "docker run -d --name <name>" not in source
        assert "rsync -az --delete" not in source
    assert "mutation locks" in agents
    assert "complete" in agents and "rollback" in agents


def test_deploy_copies_source_bound_native_operational_tools() -> None:
    workflow = DEPLOY_WORKFLOW.read_text()
    script = DEPLOY_SH.read_text()
    assert POSTGRES_PREFLIGHT.exists()  # Retain isolated historical tooling.
    for name in (
        "native-deploy-tools.sh",
        "crawler-deploy-tools-amd64",
        "crawler-deploy-tools-arm64",
        "crawler-deploy-tools.source",
        "crawler-deploy-tools.sha256",
    ):
        assert f"apps/crawler/scripts/{name}" in workflow
        assert f"scripts/{name}" in script
    assert 'build-deploy-tools.sh "$GITHUB_SHA"' in workflow
    initialization = script.index("\ninitialize_native_deploy_tools\n")
    preflight = script.index("\nrun_native_postgresql_preflight\n")
    quiesce = script.index("\nstop_crawler_services 60")
    assert initialization < preflight < quiesce


def test_typesense_readiness_is_required_before_arming_crawler_rollback() -> None:
    script = DEPLOY_SH.read_text()
    preflight = script.index('"${TYPESENSE_PROTOCOL}://${TYPESENSE_HOST}:${TYPESENSE_PORT}/health"')
    arm = script.index("\narm_deploy_rollback\n")

    assert preflight < arm
    assert 'json.load(sys.stdin).get("ok") is True' in script[preflight:arm]
    assert "Typesense is not ready for crawler deployment or rollback" in script[preflight:arm]


@pytest.mark.parametrize(
    "fault", [None, "source", "compiled", "digest", "missing", "symlink", "extra-manifest"]
)
def test_native_deployment_artifact_admission(
    tmp_path: Path,
    native_deploy_tools_binary: Path,
    fault: str | None,
) -> None:
    incoming = tmp_path / "incoming"
    scripts = incoming / "scripts"
    scripts.mkdir(parents=True)
    binaries = tmp_path / "bin"
    binaries.mkdir()
    _write_executable(binaries / "uname", "#!/bin/sh\necho arm64\n")
    # Portable test implementation of the Linux checksum utility. The two
    # real host-architecture Go binaries below are executed without a shell.
    _write_executable(
        binaries / "sha256sum",
        "#!/usr/bin/env python3\nfrom pathlib import Path\nimport hashlib, sys\n"
        "assert sys.argv[1:] == ['--strict', '--status', '-c', 'crawler-deploy-tools.sha256']\n"
        "for line in Path(sys.argv[-1]).read_text().splitlines():\n"
        " digest, name = line.split('  ')\n"
        " if hashlib.sha256(Path(name).read_bytes()).hexdigest() != digest: sys.exit(1)\n",
    )
    names = ["crawler-deploy-tools-amd64", "crawler-deploy-tools-arm64"]
    for name in names:
        shutil.copyfile(native_deploy_tools_binary, scripts / name)
        (scripts / name).chmod(0o755)
    revision = "c" * 40
    (scripts / "crawler-deploy-tools.source").write_text(revision + "\n")
    manifest = scripts / "crawler-deploy-tools.sha256"

    def write_manifest() -> None:
        manifest.write_text(
            "".join(
                f"{hashlib.sha256((scripts / name).read_bytes()).hexdigest()}  {name}\n"
                for name in names
            )
        )

    write_manifest()
    if fault == "source":
        revision = "d" * 40
    elif fault == "compiled":
        revision = "d" * 40
        (scripts / "crawler-deploy-tools.source").write_text(revision + "\n")
    elif fault == "digest":
        with (scripts / names[0]).open("ab") as output:
            output.write(b"changed")
    elif fault == "missing":
        (scripts / names[0]).unlink()
    elif fault == "symlink":
        (scripts / names[0]).unlink()
        (scripts / names[0]).symlink_to(native_deploy_tools_binary)
    elif fault == "extra-manifest":
        with manifest.open("a") as output:
            output.write("0" * 64 + "  unexpected\n")
    launcher = REPO_ROOT / "apps/crawler/scripts/native-deploy-tools.sh"
    result = subprocess.run(
        [
            "bash",
            "-c",
            'set -euo pipefail; source "$TEST_LAUNCHER"; '
            'initialize_native_deploy_tools; env -i "$NATIVE_DEPLOY_TOOLS" --build-info',
        ],
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            "PATH": f"{binaries}:{os.environ['PATH']}",
            "INCOMING_DIR": str(incoming),
            "JOBSEEK_DEPLOY_REVISION": revision,
            "TEST_LAUNCHER": str(launcher),
        },
    )
    if fault is None:
        assert result.returncode == 0, result.stderr
        assert result.stdout == '{"source_revision":"' + revision + '"}\n'
    else:
        assert result.returncode != 0
        assert "ERROR:" in result.stderr
        assert result.stdout == ""


def test_native_preflight_environment_is_scoped(tmp_path: Path) -> None:
    binary = tmp_path / "preflight"
    _write_executable(binary, "#!/bin/sh\n/usr/bin/env\n")
    result = subprocess.run(
        [
            "bash",
            "-c",
            'set -euo pipefail; source "$TEST_LAUNCHER"; run_native_postgresql_preflight',
        ],
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            "TEST_LAUNCHER": str(REPO_ROOT / "apps/crawler/scripts/native-deploy-tools.sh"),
            "NATIVE_DEPLOY_TOOLS": str(binary),
            "GRAFANA_PROM_URL": "fixture-url",
            "GRAFANA_PROM_USERNAME": "fixture-user",
            "GRAFANA_PROM_PASSWORD": "fixture-password",
            "UNRELATED_TEST_SECRET": "must-not-reach-preflight",
        },
    )
    assert result.returncode == 0, result.stderr
    keys = {line.split("=", 1)[0] for line in result.stdout.splitlines()}
    assert keys <= {
        "GRAFANA_PROM_URL",
        "GRAFANA_PROM_USERNAME",
        "GRAFANA_PROM_PASSWORD",
        "PWD",
        "SHLVL",
        "_",
    }
    assert "must-not-reach-preflight" not in result.stdout
    assert "GRAFANA_PROM_PASSWORD=fixture-password" in result.stdout


def test_postgresql_archive_push_uses_shared_repository_lock() -> None:
    expected = "flock -s /var/spool/pgbackrest/repository.lock pgbackrest"

    assert expected in (REPO_ROOT / "deploy/backups/postgresql/migrate-container.sh").read_text()
    assert expected in (REPO_ROOT / "deploy/networking/harden-postgresql.sh").read_text()


def test_deploy_sources_pull_helpers_and_workflow_copies_them() -> None:
    script = DEPLOY_SH.read_text()
    workflow = DEPLOY_WORKFLOW.read_text()

    source = script.index('source "$INCOMING_DIR/deploy_helpers.sh"')
    pull = script.index("\npull_deploy_images\n")

    assert source < pull
    assert "apps/crawler/deploy_helpers.sh" in workflow
    assert DEPLOY_HELPERS_SH.exists()


def test_deploy_oneoff_guard_uses_compose_labels_and_reports_context() -> None:
    script = DEPLOY_SH.read_text()

    assert 'COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-$(basename "$DEPLOY_DIR")}"' in script
    assert "export COMPOSE_PROJECT_NAME" in script
    assert "label=com.docker.compose.project=${COMPOSE_PROJECT_NAME}" in script
    assert "label=com.docker.compose.oneoff=True" in script
    assert "Container ID\\tName\\tImage\\tStatus\\tCompose service\\tCommand" in script
    assert "Wait for the one-off job to finish" in script


def test_deploy_blocks_named_typesense_maintenance_containers() -> None:
    script = DEPLOY_SH.read_text()

    assert "name=^/crawler-(backfill|refresh)-typesense-" in script
    assert "inline crawler sync also refreshes Typesense" in script
    assert "Wait for the maintenance job to finish" in script


def test_deploy_disk_preflight_prunes_only_safe_reclaimable_docker_state() -> None:
    script = DEPLOY_SH.read_text()

    assert "docker builder prune -af" in script
    assert "docker image prune -af" in script
    assert "DEPLOY_MIN_FREE_KB" in script
    assert "df -Pk" in script
    assert "docker system prune" not in script
    assert "docker volume prune" not in script

    preflight = script[
        script.index("ensure_deploy_disk_headroom() {") : script.index(
            "verify_compose_service_image() {"
        )
    ]
    assert preflight.index("docker builder prune -af") < preflight.index("docker image prune -af")
    assert script.rstrip().splitlines()[-2] == "docker image prune -f || true"


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _install_release_verifier_tools(binary_dir: Path) -> None:
    _write_executable(
        binary_dir / "sha256sum",
        "#!/usr/bin/env python3\n"
        "from pathlib import Path\n"
        "import hashlib\n"
        "import sys\n"
        "path = Path(sys.argv[-1])\n"
        "if sys.argv[1:] == ['--strict', '--status', '-c', 'crawler-deploy-tools.sha256']:\n"
        "    for line in path.read_text().splitlines():\n"
        "        digest, name = line.split('  ')\n"
        "        if hashlib.sha256(Path(name).read_bytes()).hexdigest() != digest: sys.exit(1)\n"
        "else:\n"
        "    print(f'{hashlib.sha256(path.read_bytes()).hexdigest()}  {path}')\n",
    )
    _write_executable(
        binary_dir / "stat",
        "#!/usr/bin/env python3\n"
        "import os\n"
        "import stat\n"
        "import sys\n"
        "assert sys.argv[1:3] == ['-c', '%a'], sys.argv\n"
        "print(f'{stat.S_IMODE(os.lstat(sys.argv[3]).st_mode):o}')\n",
    )


def test_alloy_uses_explicit_persistent_storage_path() -> None:
    compose = yaml.safe_load(COMPOSE_FILE.read_text())
    alloy = compose["services"]["alloy"]

    assert "alloy-data:/data-alloy" in alloy["volumes"]
    assert "--storage.path=/data-alloy" in alloy["command"]
    assert compose["volumes"]["alloy-data"]["external"] is True
    assert compose["volumes"]["alloy-data"]["name"] == "${COMPOSE_PROJECT_NAME}_alloy-data"


def test_alloy_state_migrates_before_compose_can_recreate_it() -> None:
    script = DEPLOY_SH.read_text()

    migration = script.index("\nprepare_alloy_state_volume\n")
    first_activation = script.index("docker compose up -d --force-recreate alloy", migration)
    stack_start = script.index(
        'docker compose up -d "${CRAWLER_STACK_SERVICES[@]}"', first_activation
    )
    forced_recreate = script.index("docker compose up -d --force-recreate alloy", stack_start)

    assert migration < first_activation < stack_start < forced_recreate
    assert 'docker stop --time=30 "$alloy_container"' in script
    assert 'docker cp "${alloy_container}:/data-alloy/." "$staging/"' in script
    assert ".jobseek-persistent-state" in script
    assert 'normalize_alloy_state_volume "$volume_name"' in script
    assert "chown -R 0:0 /data-alloy && chmod 0700 /data-alloy" in script
    assert "grafana/alloy:latest" not in script
    assert "http://127.0.0.1:12346/-/ready" in script


@pytest.mark.parametrize(
    "fault",
    ["source", "compiled", "digest", "missing", "symlink", "helper-symlink", "extra-manifest"],
)
def test_csv_runner_rejects_unbound_native_artifacts_before_publication(
    tmp_path: Path, native_csv_tools_directory: Path, fault: str
) -> None:
    tools = tmp_path / "tools"
    shutil.copytree(native_csv_tools_directory, tools)
    environment = {
        **os.environ,
        "JOBSEEK_DEPLOY_DIR": str(tmp_path),
        "JOBSEEK_CSV_NATIVE_TOOL_DIR": str(tools),
    }
    first = tools / "crawler-deploy-tools-amd64"
    manifest = tools / "crawler-deploy-tools.sha256"
    if fault == "source":
        environment["JOBSEEK_CSV_TOOL_REVISION"] = "d" * 40
    elif fault == "compiled":
        environment["JOBSEEK_CSV_TOOL_REVISION"] = "d" * 40
        (tools / "crawler-deploy-tools.source").write_text("d" * 40 + "\n")
    elif fault == "digest":
        with first.open("ab") as output:
            output.write(b"changed")
    elif fault == "missing":
        first.unlink()
    elif fault == "symlink":
        first.unlink()
        first.symlink_to(native_csv_tools_directory / first.name)
    elif fault == "helper-symlink":
        helper = tools / "native-deploy-tools.sh"
        helper.unlink()
        helper.symlink_to(native_csv_tools_directory / helper.name)
    else:
        with manifest.open("a") as output:
            output.write("0" * 64 + "  unexpected\n")
    binaries = tmp_path / "bin"
    binaries.mkdir()
    _install_release_verifier_tools(binaries)
    environment["PATH"] = f"{binaries}:{os.environ['PATH']}"
    bash = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").exists() else "bash"
    result = subprocess.run(
        [bash, str(CSV_SYNC_HOST), "--recover-only"],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "deployment" in result.stderr
    assert not (tmp_path / ".crawler-data-publication.env").exists()
    assert not (tmp_path / ".crawler-active-release").exists()


def test_csv_native_artifacts_bind_trusted_runner_not_requested_data_revision() -> None:
    workflow = yaml.safe_load(SYNC_DATA_WORKFLOW.read_text())
    job = workflow["jobs"]["sync"]
    assert job["env"]["JOBSEEK_CSV_TOOL_REVISION"] == "${{ github.sha }}"
    steps = {step["name"]: step for step in job["steps"]}
    trusted = steps["Check out trusted CSV sync runner"]["with"]
    assert trusted["ref"] == "${{ github.sha }}"
    assert "apps/crawler/go/deploy-tools" in trusted["sparse-checkout"]
    assert (
        steps["Check out revision-pinned CSV data"]["with"]["ref"]
        == "${{ inputs.revision || github.sha }}"
    )
    build = steps["Build source-bound native CSV verification tools"]["run"]
    assert 'build-deploy-tools.sh "$GITHUB_SHA" scripts' in build
    assert "SYNC_REVISION" not in build
    copied = steps["Copy locked CSV release-evidence helpers to Hetzner"]["with"]["source"].split(
        ","
    )
    for name in (
        "native-deploy-tools.sh",
        "crawler-deploy-tools-amd64",
        "crawler-deploy-tools-arm64",
        "crawler-deploy-tools.source",
        "crawler-deploy-tools.sha256",
    ):
        assert f"scripts/{name}" in copied
    assert "JOBSEEK_CSV_TOOL_REVISION" in steps["Run sync via SSH"]["with"]["envs"].split(",")


def test_crawler_image_stays_on_python_313_for_fasttext_wheels() -> None:
    dockerfile = DOCKERFILE.read_text()
    dockerignore = DOCKERIGNORE.read_text().splitlines()

    assert "FROM docker.io/library/python:3.13.15-slim-trixie@sha256:" in dockerfile
    assert "python:3.14" not in dockerfile
    assert "ghcr.io/astral-sh/uv:0.12.3@sha256:" in dockerfile
    assert "ghcr.io/astral-sh/uv:latest" not in dockerfile
    assert "scripts/*" in dockerignore
    assert "scripts/" not in dockerignore
