"""Safety contracts for the ordinary Hetzner ATS inventory runner."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "deploy" / "ats-inventory"
RUNNER = DEPLOY / "run.sh"
CONTROL = DEPLOY / "control.sh"
INSTALLER = DEPLOY / "install-host.sh"
RECEIVER = DEPLOY / "install-host-from-stdin.sh"
REMOTE = DEPLOY / "deploy-remote.sh"
TOKEN_HELPER = DEPLOY / "github-app-token.py"
STATUS_HELPER = DEPLOY / "status.py"
BOUNDED_TEE = DEPLOY / "bounded-tee.py"
REGISTRY_SNAPSHOT = DEPLOY / "registry-snapshot.py"
NETWORK_HELPER = DEPLOY / "network.sh"
NETWORK_PROBE = DEPLOY / "network-probe.py"
SERVICE = ROOT / "deploy" / "systemd" / "jobseek-ats-inventory.service"
NETWORK_SERVICE = ROOT / "deploy" / "systemd" / "jobseek-ats-inventory-network.service"
TIMER = ROOT / "deploy" / "systemd" / "jobseek-ats-inventory.timer"
WORKFLOW = ROOT / ".github" / "workflows" / "deploy-ats-inventory.yml"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


token_helper = _load("ats_inventory_github_app_token", TOKEN_HELPER)
status_helper = _load("ats_inventory_status", STATUS_HELPER)
bounded_tee = _load("ats_inventory_bounded_tee", BOUNDED_TEE)
registry_snapshot = _load("ats_inventory_registry_snapshot", REGISTRY_SNAPSHOT)
network_probe = _load("ats_inventory_network_probe", NETWORK_PROBE)


def test_shell_surfaces_parse() -> None:
    for path in (RUNNER, CONTROL, INSTALLER, RECEIVER, REMOTE, NETWORK_HELPER):
        result = subprocess.run(
            ["bash", "-n", str(path)], capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, f"{path}: {result.stderr}"


def test_registry_snapshot_copies_exact_attested_active_generation(tmp_path: Path) -> None:
    release_root = tmp_path / "releases"
    generation = release_root / "release-abc.123"
    data = generation / "data"
    snapshot_root = tmp_path / "snapshots"
    data.mkdir(parents=True)
    snapshot_root.mkdir()
    companies = b"slug,name\nacme,Acme\n"
    boards = b"company_slug,board_url\nacme,https://acme.test/jobs\n"
    (data / "companies.csv").write_bytes(companies)
    (data / "boards.csv").write_bytes(boards)
    rows = "".join(
        f"{hashlib.sha256(body).hexdigest()}  {name}\n"
        for name, body in sorted((("companies.csv", companies), ("boards.csv", boards)))
    )
    files_manifest = rows.encode()
    (generation / "data-files.sha256").write_bytes(files_manifest)
    manifest_digest = hashlib.sha256(files_manifest).hexdigest()
    (generation / "release.manifest").write_text(
        "\n".join(
            (
                "RELEASE_FORMAT_VERSION=3",
                f"DATA_FILES_SHA256={manifest_digest}",
                f"DATA_CONTRACT_SHA256={manifest_digest}",
            )
        )
        + "\n",
        encoding="utf-8",
    )
    image = f"ghcr.io/colophon-group/jobseek-crawler@sha256:{'a' * 64}"
    revision = "b" * 40
    (generation / "success.env").write_text(
        f"CRAWLER_IMAGE_REF={image}\nJOBSEEK_DEPLOY_REVISION={revision}\n",
        encoding="utf-8",
    )
    pointer = tmp_path / "active"
    pointer.symlink_to(generation)

    snapshot = registry_snapshot.prepare_registry_snapshot(
        active_release_pointer=pointer,
        active_release_root=release_root,
        snapshot_root=snapshot_root,
        expected_image=image,
        expected_revision=revision,
    )

    assert snapshot.parent == snapshot_root
    assert (snapshot / "companies.csv").read_bytes() == companies
    assert (snapshot / "boards.csv").read_bytes() == boards

    (data / "boards.csv").write_text("tampered", encoding="utf-8")
    with pytest.raises(RuntimeError, match="exact manifest"):
        registry_snapshot.prepare_registry_snapshot(
            active_release_pointer=pointer,
            active_release_root=release_root,
            snapshot_root=snapshot_root,
            expected_image=image,
            expected_revision=revision,
        )


def test_app_jwt_is_short_lived_and_signed_without_key_material_in_argv(
    tmp_path: Path, monkeypatch
) -> None:
    seen: list[list[str]] = []

    def fake_run(argv, **kwargs):
        seen.append(argv)
        assert kwargs["input"].count(b".") == 1
        return SimpleNamespace(returncode=0, stdout=b"signature")

    monkeypatch.setattr(token_helper.subprocess, "run", fake_run)
    private_key = tmp_path / "private-key"
    private_key.write_text("secret-key-material", encoding="utf-8")
    jwt = token_helper.build_app_jwt("123", private_key, now=1_800_000_000)
    payload_segment = jwt.split(".")[1]
    padding = "=" * (-len(payload_segment) % 4)
    payload = json.loads(base64.urlsafe_b64decode(payload_segment + padding))

    assert payload == {"iat": 1_799_999_940, "exp": 1_800_000_540, "iss": "123"}
    assert seen == [["openssl", "dgst", "-sha256", "-sign", str(private_key)]]
    assert "secret-key-material" not in " ".join(seen[0])


def test_status_is_atomic_bounded_and_preserves_last_success(tmp_path: Path) -> None:
    state = tmp_path / "state"
    log = tmp_path / "run.log"
    report = {
        "data_only": True,
        "rows": 10,
        "coverage": {},
        "impact": {},
        "candidate_issues": {},
    }
    log.write_text(
        json.dumps({"event": "ats_inventory.complete", "report": report}) + "\n",
        encoding="utf-8",
    )
    first = status_helper.record(
        state,
        log,
        return_code=0,
        requested_mode="report",
        effective_mode="report",
        rollout_cap=1,
        started_at=100,
        finished_at=120,
    )
    assert first["last_attempt_success"] == 1
    assert first["last_attempt_degraded"] == 0
    assert first["last_success_unixtime"] == 120
    assert first["last_success_report"] == report
    assert os.stat(state / "status" / "current.json").st_mode & 0o777 == 0o640

    log.write_text("container failed before report\n", encoding="utf-8")
    failed = status_helper.record(
        state,
        log,
        return_code=1,
        requested_mode="refill",
        effective_mode="refill",
        rollout_cap=5,
        started_at=130,
        finished_at=140,
    )
    assert failed["last_attempt_success"] == 0
    assert failed["last_success_unixtime"] == 120
    assert failed["report"] is None
    assert failed["last_success_report"] == report

    for number in range(150, 190):
        status_helper.record(
            state,
            log,
            return_code=1,
            requested_mode="report",
            effective_mode="report",
            rollout_cap=1,
            started_at=number - 1,
            finished_at=number,
        )
    assert len(list((state / "status" / "history").glob("*.json"))) == 32


def test_bounded_logger_mirrors_stream_and_retains_parseable_tail(tmp_path: Path) -> None:
    output = tmp_path / "run.log"
    completion = json.dumps(
        {"event": "ats_inventory.complete", "report": {"data_only": True}}
    ).encode()
    source = b"x" * 5000 + b"\n" + completion + b"\n"

    result = subprocess.run(
        [
            sys.executable,
            str(BOUNDED_TEE),
            "--output",
            str(output),
            "--max-bytes",
            "2048",
        ],
        input=source,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    assert result.stdout == source
    assert output.stat().st_size <= 2048
    assert output.read_bytes() == completion + b"\n"


def test_rate_limited_complete_report_is_degraded_not_fresh_success(tmp_path: Path) -> None:
    state = tmp_path / "state"
    log = tmp_path / "run.log"
    report = {
        "data_only": True,
        "candidate_issues": {"status": "rate_limited_preflight"},
    }
    log.write_text(
        json.dumps({"event": "ats_inventory.complete", "report": report}) + "\n",
        encoding="utf-8",
    )

    status = status_helper.record(
        state,
        log,
        return_code=0,
        requested_mode="refill",
        effective_mode="refill",
        rollout_cap=1,
        started_at=100,
        finished_at=120,
    )

    assert status["last_attempt_success"] == 0
    assert status["last_attempt_degraded"] == 1
    assert status["last_success_unixtime"] == 0
    assert status["report"] == report


def test_runner_uses_immutable_image_ephemeral_token_and_bounded_resources() -> None:
    source = RUNNER.read_text(encoding="utf-8")
    assert 'image="$(read_exact_release "$release_file" CRAWLER_IMAGE_REF)"' in source
    assert "jobseek-crawler@sha256:[0-9a-f]{64}" in source
    assert "ghcr.io/colophon-group/jobseek-crawler:latest" not in source
    assert "jobseek-ats-inventory-host.lock" in source
    assert "flock -n 9" in source
    assert '--user "${CONTAINER_UID}:${CONTAINER_GID}"' in source
    assert "ATS inventory service must run as a non-root host user" in source
    assert "--read-only" in source
    assert "--cap-drop ALL" in source
    assert "--security-opt no-new-privileges" in source
    assert "--memory 1536m" in source
    assert "--cpus 1.0" in source
    assert "--pids-limit 256" in source
    assert "type=bind,src=$CACHE_ROOT,dst=/state/cache" in source
    assert "type=bind,src=$REGISTRY_SNAPSHOT,dst=/app/data,readonly" in source
    assert "type=bind,src=$STATE_ROOT,dst=/state" not in source
    assert "com.docker.compose.oneoff" not in source
    assert "com.docker.compose.project" not in source
    assert "mktemp /run/lock/jobseek-ats-inventory-log" in source
    assert "run_phase 9900s data off 0" in source
    assert 'run_phase 2700s github "$effective_mode" 1' in source
    assert "jobseek-ats-inventory-bounded-tee" in source
    assert "--max-bytes 16777216" in source
    assert source.index("run_phase 9900s data off 0") < source.index(
        "jobseek-ats-inventory-github-token"
    )
    assert "--impact" in source
    assert '--candidate-issues "$candidate_mode"' in source
    assert '--queue-rollout-cap "$rollout_cap"' in source
    assert "--github-token-file /run/credentials/github-token" in source
    assert "GH_TOKEN=" not in source
    assert "--env-file" not in source
    assert "kalil0321/ats-scrapers" not in source
    assert "pip install" not in source
    assert "npm install" not in source
    assert "writes-disabled" in source
    assert "effective_mode=report" in source
    assert source.count("apply_write_gate") >= 3
    assert "NETWORK=jobseek-ats-inventory-egress" in source
    assert '--network "$NETWORK"' in source
    assert "--dns 1.1.1.1" in source and "--dns 1.0.0.1" in source
    assert "--network host" not in source
    assert "--network bridge" not in source
    assert "jobseek-ats-inventory-network.verified" in source
    assert "ACTIVE_RELEASE_ROOT=/home/deploy/.crawler-release-generations" in source
    assert "jobseek-ats-inventory-registry-snapshot" in source
    assert (
        "committed crawler CSV snapshot does not match its exact manifest"
        in REGISTRY_SNAPSHOT.read_text(encoding="utf-8")
    )
    assert "flock --shared -w 300 8" in source
    assert source.index("flock --shared -w 300 8") < source.index(
        'prepare_registry_snapshot "$image" "$crawler_revision"'
    )
    assert source.index('prepare_registry_snapshot "$image" "$crawler_revision"') < source.index(
        "run_phase 9900s data off 0"
    )
    assert "attestation_age >= 0 && attestation_age <= 300" in source
    assert "root:deploy:640" in source
    assert source.index("STATUS_ARMED=1") < source.index('[[ -r "$CONFIG" ]]')
    assert source.rindex("apply_write_gate") < source.index(
        'run_phase 2700s github "$effective_mode" 1'
    )


@pytest.mark.parametrize(
    ("marker", "inspect_status", "expected", "legacy"),
    [
        ("v1", 0, "/usr/local/bin/go-ats-inventory", "0"),
        ("", 0, "/app/.venv/bin/crawler ats-inventory", "1"),
        ("v2", 0, None, None),
        ("", 7, None, None),
    ],
)
def test_native_inventory_image_selection_preserves_explicit_old_image_rollback(
    marker: str, inspect_status: int, expected: str | None, legacy: str | None
) -> None:
    source = RUNNER.read_text(encoding="utf-8")
    function = (
        "select_inventory_command() {"
        + source.split("select_inventory_command() {", 1)[1].split("\n}\n", 1)[0]
        + "\n}\n"
    )
    script = (
        """set -euo pipefail
    docker() {
      [[ "$1" == image && "$2" == inspect && "${@: -1}" == test-digest ]] || return 9
      (( INSPECT_STATUS == 0 )) || return "$INSPECT_STATUS"
      printf '%s' "$IMAGE_MARKER"
    }
    """
        + function
        + """
    select_inventory_command test-digest
    printf '%s\\n' "${ats_command[*]}" "$ats_legacy"
    """
    )
    result = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        env={**os.environ, "IMAGE_MARKER": marker, "INSPECT_STATUS": str(inspect_status)},
        check=False,
    )
    if expected is None:
        assert result.returncode != 0
        assert result.stdout == ""
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == [expected, legacy]
    assert '"${ats_command[@]}"' in source
    assert source.index('select_inventory_command "$image"') < source.index("flock -u 8")
    dockerfile = (ROOT / "apps/crawler/Dockerfile").read_text(encoding="utf-8")
    assert 'LABEL org.jobseek.crawler.native-ats-inventory="v1"' in dockerfile
    assert "COPY --from=go-ats-inventory-build /out/go-ats-inventory" in dockerfile


@pytest.mark.parametrize(
    ("marker", "inspect_status", "expected"),
    [
        (
            "v1",
            0,
            "/usr/local/bin/go-ats-inventory host-network-probe verify /run/probe/endpoints.json",
        ),
        (
            "",
            0,
            "/app/.venv/bin/python /run/probe/network-probe.py verify /run/probe/endpoints.json",
        ),
        ("v2", 0, None),
        ("", 7, None),
    ],
)
def test_native_network_probe_keeps_explicit_retained_image_reversal(
    tmp_path: Path, marker: str, inspect_status: int, expected: str | None
) -> None:
    source = NETWORK_HELPER.read_text()
    function = (
        "select_probe_command() {"
        + source.split("select_probe_command() {", 1)[1].split("\n}\n", 1)[0]
        + "\n}\n"
    )
    legacy = tmp_path / "retained-probe.py"
    legacy.write_text("# retained image fixture\n")
    result = subprocess.run(
        [
            "bash",
            "-c",
            """set -euo pipefail
docker() {
  [[ "$1" == image && "$2" == inspect && "${@: -1}" == test-digest ]] || return 9
  (( INSPECT_STATUS == 0 )) || return "$INSPECT_STATUS"
  printf '%s' "$IMAGE_MARKER"
}
ENDPOINTS=/test/endpoints
"""
            + function
            + """
select_probe_command test-digest
printf '%s\\n' "${probe_command[*]}"
""",
        ],
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            "IMAGE_MARKER": marker,
            "INSPECT_STATUS": str(inspect_status),
            "LEGACY_PROBE": str(legacy),
        },
    )
    if expected is None:
        assert result.returncode != 0
        assert result.stdout == ""
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == expected
    assert source.index('select_probe_command "$image"') < source.index("\nremove_firewall\n")
    assert '--entrypoint "${probe_command[0]}"' in source
    assert '"${probe_command[@]:1}"' in source


def test_control_and_installer_are_fail_closed_and_rollback_safe() -> None:
    control = CONTROL.read_text(encoding="utf-8")
    installer = INSTALLER.read_text(encoding="utf-8")
    assert "disable)" in control
    assert "systemctl stop jobseek-ats-inventory.service" in control
    assert "cache and ledger retained" in control
    assert "configure)" in control and "enable)" in control
    assert "1|5|25" in control
    assert "writes-disabled" in control
    assert "restore_previous" in installer
    assert "stop_unit_if_present jobseek-ats-inventory.timer" in installer
    assert "stop_unit_if_present jobseek-ats-inventory.service" in installer
    quiesce = installer[
        installer.index("stop_unit_if_present jobseek-ats-inventory.timer") : installer.index(
            'install -d -o root -g deploy -m 0750 "$STATE_ROOT"'
        )
    ]
    assert "|| true" not in quiesce
    assert "SERVICE_WAS_ACTIVE" in installer
    assert 'install -d -o root -g deploy -m 0750 "$STATE_ROOT"' in installer
    assert 'install -d -o deploy -g deploy -m 0770 "$STATE_ROOT/registry-snapshots"' in installer
    assert "TIMER_WAS_ENABLED" in installer and "TIMER_WAS_ACTIVE" in installer
    assert "systemd-analyze verify" in installer
    assert "systemctl enable jobseek-ats-inventory.timer" in installer
    assert "systemctl start jobseek-ats-inventory.timer" in installer
    assert "ATS_INVENTORY_MODE=report" in installer
    assert "ATS_INVENTORY_ROLLOUT_CAP=1" in installer
    assert 'install -o root -g deploy -m 0640 /dev/null "$CONFIG_ROOT/writes-disabled"' in installer
    assert "jobseek-crawler-mutation.lock" in installer
    assert ".crawler-active-release/success.env" in installer
    assert "acceptance-crawler.env" in installer
    assert "acceptance-cache" in installer
    files = installer.partition("FILES=(")[2].partition(")")[0]
    assert "writes-disabled" not in files
    runner = RUNNER.read_text(encoding="utf-8")
    assert '[[ -e "$WRITE_DISABLED" || -e "$ACCEPTANCE_PIN" ]]' in runner
    assert 'exec 8<"$CRAWLER_LOCK"' in installer
    assert 'exec 8>"$CRAWLER_LOCK"' not in installer
    assert 'runuser -u deploy -- "$HOST_BINARY_CANDIDATE" host-create-lock' in installer
    host_tools = (ROOT / "apps/crawler/go/ats-inventory/host_tools.go").read_text()
    assert "syscall.O_EXCL|syscall.O_NOFOLLOW" in host_tools.replace(" ", "")
    assert "/usr/local/libexec/jobseek-ats-inventory-host" in files
    assert "jobseek-ats-inventory-network-probe-legacy.py" in files
    assert 'host-capabilities)" == jobseek.ats-host-tools/v1' in installer
    # /run is deliberately noexec in production. An executable preflight must
    # use the root-owned installed helper filesystem without relaxing that mount.
    candidate = (
        'HOST_BINARY_CANDIDATE="$(mktemp /usr/local/libexec/.jobseek-ats-inventory-host.XXXXXX)"'
    )
    assert candidate in installer
    assert "mktemp /run/jobseek-ats-inventory-host." not in installer
    assert installer.index(
        "install -d -o root -g root -m 0755 /usr/local/libexec"
    ) < installer.index(candidate)
    assert (
        installer.index(candidate)
        < installer.index('chmod 0755 "$HOST_BINARY_CANDIDATE"')
        < installer.index("host-capabilities")
    )
    assert '[[ -z "$HOST_BINARY_CANDIDATE" ]] || rm -f -- "$HOST_BINARY_CANDIDATE"' in installer
    assert installer.index("host-capabilities") < installer.index("\nopen_shared_crawler_lock\n")
    assert 'chown deploy:deploy "$CRAWLER_LOCK"' in installer
    acceptance = installer.index("systemctl start jobseek-ats-inventory.service")
    disarm = installer.rindex("ROLLBACK_ARMED=0")
    assert acceptance < disarm
    initial_disarm = installer.index("ROLLBACK_ARMED=0")
    exact_gate = installer.index(
        '[[ "$(read_exact_release JOBSEEK_DEPLOY_REVISION)" == "$EXPECTED_CRAWLER_REVISION" ]]'
    )
    arm = installer.index("ROLLBACK_ARMED=1")
    first_mutation = installer.index("stop_unit_if_present jobseek-ats-inventory.timer")
    assert initial_disarm < exact_gate < arm < first_mutation
    assert "host-acceptance" in installer
    assert 'hostInteger(payload["last_attempt_success"]) != 1' in host_tools
    assert 'payload["effective_mode"] != "report"' in host_tools
    assert "GitHub App private key is not PEM encoded" in installer
    assert "JOBSEEK_GITHUB_APP_PRIVATE_KEY_FILE" in installer
    receiver = RECEIVER.read_text(encoding="utf-8")
    assert '"$payload_size" -le 131072' in receiver
    assert "${#fields[@]} -eq 7" in receiver
    assert "JOBSEEK_EXPECTED_CRAWLER_IMAGE_TAG" in receiver
    assert "JOBSEEK_EXPECTED_CRAWLER_IMAGE_REF" in receiver
    assert "JOBSEEK_EXPECTED_CRAWLER_DEPLOY_REVISION" in receiver
    assert "jobseek-ats-inventory-network.service" in installer
    assert "jobseek-ats-inventory-network-probe" in installer
    assert 'network.sh" teardown' in installer


def test_systemd_timer_is_twice_daily_persistent_randomized_and_hardened() -> None:
    service = SERVICE.read_text(encoding="utf-8")
    timer = TIMER.read_text(encoding="utf-8")
    for credential in (
        "github-app-id",
        "github-app-installation-id",
        "github-app-private-key",
    ):
        assert f"LoadCredential={credential}:" in service
    assert "User=deploy" in service
    assert "NoNewPrivileges=true" in service
    assert "ProtectSystem=strict" in service
    assert "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6" in service
    assert "ReadWritePaths=/run/lock /var/lib/jobseek-ats-inventory" in service
    assert "Requires=docker.service jobseek-ats-inventory-network.service" in service
    network_service = NETWORK_SERVICE.read_text(encoding="utf-8")
    assert "User=root" in network_service
    assert "ExecStart=/usr/local/sbin/jobseek-ats-inventory-network ensure" in network_service
    assert "ReadWritePaths=/run/lock" in network_service
    assert timer.count("OnCalendar=") == 2
    assert "OnCalendar=*-*-* 03:00:00 UTC" in timer
    assert "OnCalendar=*-*-* 15:00:00 UTC" in timer
    assert "Persistent=true" in timer
    assert "RandomizedDelaySec=45m" in timer


def test_workflow_uses_protected_app_credentials_native_ssh_and_provisions_label() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "environment: production" in workflow
    assert "issues: write" in workflow
    assert "gh label create source:ats-inventory" in workflow
    assert "ATS_INVENTORY_GITHUB_APP_ID" in workflow
    assert "ATS_INVENTORY_GITHUB_APP_INSTALLATION_ID" in workflow
    assert "ATS_INVENTORY_GITHUB_APP_PRIVATE_KEY" in workflow
    assert "HETZNER_CRAWLER_KNOWN_HOSTS" in workflow
    assert "HETZNER_BACKUP_KNOWN_HOSTS" not in workflow
    assert "deploy-remote.sh" in workflow
    assert "deploy/ats-inventory/network-probe.py" in workflow
    assert "deploy/ats-inventory/registry-snapshot.py" in workflow
    assert "deploy/systemd/jobseek-ats-inventory-network.service" in workflow
    assert 'PYTHONPYCACHEPREFIX="$RUNNER_TEMP/ats-inventory-pycache"' in workflow
    assert 'PYTHONDONTWRITEBYTECODE: "1"' in workflow
    assert "expected_tag=current" in workflow
    assert "expected_revision=current" in workflow
    assert "derive-crawler-build-version.mjs" in workflow
    assert '--base "$BEFORE_SHA"' in workflow
    assert "fetch-depth: 0" in workflow
    assert (
        'changed_paths="$(git diff --name-only --no-renames "$BEFORE_SHA" "$GITHUB_SHA")"'
        in workflow
    )
    assert 'done <<< "$changed_paths"' in workflow
    assert "could not classify the full push range" in workflow
    assert "full push range contains no changed paths" in workflow
    assert "'apps/crawler/contracts/v1/**'" in workflow
    assert "'apps/crawler/contracts/go.mod'" in workflow
    assert "'apps/crawler/contracts/go.sum'" in workflow
    assert "'apps/crawler/src/shared/constants.py'" in workflow
    assert "'apps/crawler/Dockerfile'" in workflow
    assert "'apps/crawler/pyproject.toml'" in workflow
    assert "'!apps/crawler/contracts/v1/**'" not in workflow
    assert "apps/crawler/contracts/v1/*) ;;" not in workflow
    # Tests validate the host runner but are not copied into its runtime image.
    assert "apps/crawler/tests/*) ;;" in workflow
    assert "inactive_v1_policy" not in workflow
    assert "#8046" not in workflow
    # VERSION, runtime v1, another contract version, and crawler source all
    # fall through to the ordinary apps/crawler/* active-runtime arm.
    assert "apps/crawler/VERSION) ;;" not in workflow
    assert "apps/crawler/contracts/v2/*) ;;" not in workflow
    # In shell case patterns, * spans slash; a ** arm is redundant and actionlint rejects it.
    assert "apps/crawler/**/*.md" not in workflow
    assert "done < <(git diff" not in workflow
    assert ".github/workflows/deploy-crawler-browser.yml" in workflow
    assert "timeout-minutes: 355" in workflow
    assert "appleboy/" not in workflow
    checkout = [line for line in workflow.splitlines() if "uses: actions/checkout@" in line]
    assert checkout and all("@v" not in line for line in checkout)
    assert "uses: astral-sh/setup-uv@bec219d" in workflow


def test_remote_deploy_waits_for_exact_image_before_quiescing_install() -> None:
    source = REMOTE.read_text(encoding="utf-8")
    image_gate = source.index("for ((attempt = 1; attempt <= 120; attempt++))")
    install = source.index("install-host-from-stdin.sh")
    assert image_gate < install
    gate = source[image_gate:install]
    assert "jobseek-crawler-mutation.lock" in source[:install]
    assert ".crawler-active-release/success.env" in source[:install]
    assert "CRAWLER_IMAGE_TAG" in gate
    assert "CRAWLER_IMAGE_REF" in gate
    assert "JOBSEEK_DEPLOY_REVISION" in gate
    assert 'exec 8<"$lock"' in source[:install]
    assert 'exec 8>"$lock"' not in source[:install]
    assert "runuser -u deploy -- python3 -c" in source[:install]
    assert "os.O_EXCL|os.O_NOFOLLOW" in source[:install]
    assert 'chown deploy:deploy "$lock"' in source[:install]
    assert "jobseek-ats-inventory-network.service" in source[:install]
    assert 'jobseek-ats-inventory-network.service)" == success' in source
    assert "/home/deploy/.env" not in gate
    assert " 60m " in source
    assert " 275m " in source
    assert " 150m " not in source
    assert " 5h " not in source


def test_runner_uses_only_committed_release_or_transactional_acceptance_pin() -> None:
    source = RUNNER.read_text(encoding="utf-8")
    assert "DEPLOY_SUCCESS=/home/deploy/.crawler-active-release/success.env" in source
    assert 'ACCEPTANCE_PIN="$STATE_ROOT/acceptance-crawler.env"' in source
    assert 'release_file="$DEPLOY_SUCCESS"' in source
    assert 'release_file="$ACCEPTANCE_PIN"' in source
    assert "JOBSEEK_DEPLOY_REVISION" in source
    assert "/home/deploy/.env" not in source


def test_runner_network_is_private_state_isolated_and_runtime_verified(tmp_path: Path) -> None:
    source = NETWORK_HELPER.read_text(encoding="utf-8")
    assert "jobseek-ats-inventory-egress" in source
    assert "br-jobseek-ats" in source
    assert "DOCKER-USER" in source
    assert "{{.FirewallBackend.Driver}}" in source
    assert "JOBSEEK-ATS-EGRESS" in source
    assert "JOBSEEK-ATS-INPUT" in source
    assert "com.docker.network.bridge.enable_icc=false" in source
    assert "{{.EnableIPv6}}" in source and "== false" in source
    for private_cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"):
        assert private_cidr in source
    assert "-p tcp --dport 443 -j ACCEPT" in source
    assert "-p udp --dport 53 -j ACCEPT" in source
    assert "docker run --rm" in source
    assert "network-probe.py verify" in source
    assert "--dns 1.1.1.1" in source and "--dns 1.0.0.1" in source
    assert "jobseek-ats-inventory-network.verified" in source
    assert "NETWORK_ID=" in source and "VERIFIED_AT=" in source
    assert "jobseek-crawler-mutation.lock" in source
    assert "flock -w 1500 8" in source
    assert "TimeoutStartSec=28m" in NETWORK_SERVICE.read_text(encoding="utf-8")
    teardown = source[source.index("teardown() {") : source.index('if [[ "$ACTION" == teardown ]]')]
    assert teardown.index('docker network rm "$NETWORK"') < teardown.index("remove_firewall")

    env_file = tmp_path / ".env"
    env_file.write_text(
        "LOCAL_DATABASE_URL=postgresql://crawler:do-not-leak@10.0.0.8:5432/crawler\n",
        encoding="utf-8",
    )
    payload = network_probe.build_endpoints(env_file=env_file, gateway="172.20.0.1")
    serialized = json.dumps(payload)
    assert "do-not-leak" not in serialized
    assert {item["label"] for item in payload["blocked"]} == {
        "crawler-host",
        "production-postgresql-1",
    }

    calls: list[tuple[str, int]] = []

    def fake_connect(host: str, port: int, timeout: float) -> None:
        del timeout
        calls.append((host, port))
        if host in {"172.20.0.1", "10.0.0.8"}:
            raise ConnectionRefusedError

    original_connect = network_probe._connect
    network_probe._connect = fake_connect
    try:
        result = network_probe.verify_endpoints(payload)
    finally:
        network_probe._connect = original_connect
    assert result["event"] == "ats_inventory.network_boundary_verified"
    assert ("10.0.0.8", 5432) in calls
