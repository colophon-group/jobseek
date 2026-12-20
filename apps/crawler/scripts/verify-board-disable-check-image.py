#!/usr/bin/env python3
"""CI only: run both board-disable check callers against an installed image.

The deploy's ``check_forward_board_disables`` (apps/crawler/deploy.sh) and the
CSV publication's ``check_board_disables`` (scripts/crawler-csv-sync-host.sh)
are extracted verbatim and run the way each caller runs them, against a
throwaway PostgreSQL database holding the ``job_board`` columns the check reads.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlparse

REMOVED_BOARDS = 26
STAGED_BOARD_URL = "https://ci.invalid/jobs"
STAGED_BOARD_SLUG = "ci-staged"
REVISION = "c" * 40
CALLERS = {
    "deploy": "gh workflow run deploy-crawler-browser.yml -R colophon-group/jobseek --ref main",
    "sync-data": "gh workflow run sync-data.yml -R colophon-group/jobseek -f revision=" + REVISION,
}


def function(source: str, name: str) -> str:
    start = source.index(name + "() {")
    return source[start : source.index("\n}\n", start) + 3]


def stage_csvs(data: Path) -> None:
    data.mkdir(parents=True)
    (data / "companies.csv").write_text(
        "slug,name,website,logo_url,icon_url,logo_type,industry,"
        "employee_count_range,founded_year,extras\n"
        f"{STAGED_BOARD_SLUG},CI Staged,https://ci.invalid,,,wordmark,,,,{{}}\n"
    )
    (data / "boards.csv").write_text(
        "company_slug,board_slug,board_url,monitor_type,monitor_config,"
        "scraper_type,scraper_config\n"
        f'{STAGED_BOARD_SLUG},{STAGED_BOARD_SLUG},{STAGED_BOARD_URL},greenhouse,"{{}}",,\n'
    )


class Database:
    def __init__(self, url: str, container: str) -> None:
        parsed = urlparse(url)
        self.user = parsed.username or ""
        self.name = parsed.path.lstrip("/")
        self.container = container
        if not self.user or not self.name.isidentifier():
            raise SystemExit("JOBSEEK_TEST_DATABASE_URL needs a user and a plain database name")

    def psql(self, database: str, sql: str) -> str:
        return subprocess.run(
            [
                "docker",
                "exec",
                "-i",
                self.container,
                "psql",
                "-U",
                self.user,
                "-d",
                database,
                "-v",
                "ON_ERROR_STOP=1",
                "-q",
                "-At",
            ],
            input=sql,
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout.strip()

    def create(self) -> None:
        self.psql("postgres", f"DROP DATABASE IF EXISTS {self.name};")
        self.psql("postgres", f"CREATE DATABASE {self.name};")
        self.psql(
            self.name,
            "CREATE TABLE job_board ("
            "board_url text NOT NULL, board_slug text, is_enabled boolean NOT NULL);",
        )

    def seed(self, removed: int) -> None:
        self.psql(
            self.name,
            "TRUNCATE job_board;"
            "INSERT INTO job_board VALUES "
            f"('{STAGED_BOARD_URL}', '{STAGED_BOARD_SLUG}', true);"
            "INSERT INTO job_board "
            "SELECT 'https://ci.invalid/removed/' || n, NULL, true "
            f"FROM generate_series(1, {removed}) AS n;",
        )

    def enabled(self) -> int:
        return int(self.psql(self.name, "SELECT count(*) FROM job_board WHERE is_enabled;"))


def deploy_harness(deploy_source: str) -> str:
    return "\n".join(
        (
            "set -Eeuo pipefail",
            'FORWARD_DATA_SNAPSHOT="$TEST_DATA"',
            'CRAWLER_IMAGE_REF="$TEST_IMAGE"',
            "OWNER=colophon-group",
            'ALLOW_BOARD_DISABLES="$TEST_ALLOWANCE"',
            "MAINTENANCE_PROVENANCE_LABELS=(",
            "  --label com.docker.compose.oneoff=True",
            "  --label jobseek.maintenance.operation=crawler-deploy-ci",
            ")",
            "export LOCAL_DATABASE_URL",
            function(deploy_source, "check_forward_board_disables"),
            "check_forward_board_disables",
        )
    )


def sync_harness(host_source: str) -> str:
    return "\n".join(
        (
            "set -euo pipefail",
            "OWNER=colophon-group",
            f"REVISION={REVISION}",
            'ALLOW_BOARD_DISABLES="$TEST_ALLOWANCE"',
            'RUNTIME_ENV_ROOT="$TEST_RUNTIME_ENV_ROOT"',
            'ACTIVE_IMAGE_REF="$TEST_IMAGE"',
            'RUNTIME_ENV=""',
            'NAME=""',
            function(host_source, "build_runtime_env"),
            function(host_source, "check_board_disables"),
            "board_check_status=0",
            'check_board_disables "$TEST_GENERATION" || board_check_status=$?',
            'exit "$board_check_status"',
        )
    )


def check_events(stdout: str) -> list[dict[str, object]]:
    events = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("msg") == "sync.registry.board_disable_check":
            events.append(event)
    return events


def main() -> None:
    image = os.environ.get("JOBSEEK_TEST_CRAWLER_IMAGE", "")
    database_url = os.environ.get("JOBSEEK_TEST_DATABASE_URL", "")
    container = os.environ.get("JOBSEEK_TEST_POSTGRES_CONTAINER", "")
    bash = shutil.which("bash")
    if not image or not database_url or not container or not shutil.which("docker") or not bash:
        raise SystemExit(
            "requires JOBSEEK_TEST_CRAWLER_IMAGE, JOBSEEK_TEST_DATABASE_URL, "
            "JOBSEEK_TEST_POSTGRES_CONTAINER, docker and bash"
        )
    repository = Path(__file__).resolve().parents[3]
    harnesses = {
        "deploy": deploy_harness((repository / "apps/crawler/deploy.sh").read_text()),
        "sync-data": sync_harness((repository / "scripts/crawler-csv-sync-host.sh").read_text()),
    }
    database = Database(database_url, container)
    database.create()

    with tempfile.TemporaryDirectory(prefix="jobseek-board-disable-check-") as temporary:
        root = Path(temporary)
        forward = root / "forward" / "data"
        stage_csvs(forward)
        generation = root / "generation"
        stage_csvs(generation / "data")
        (generation / "environment.env").write_text(
            f"LOCAL_DATABASE_URL={database_url}\n"
            "TYPESENSE_HOST=fixture.invalid\n"
            "TYPESENSE_PORT=8108\n"
            "TYPESENSE_PROTOCOL=https\n"
            "TYPESENSE_OPERATIONS_KEY=fixture\n"
        )
        runtime_env_root = root / "runtime-env"
        runtime_env_root.mkdir()
        environment = {
            **os.environ,
            "TEST_IMAGE": image,
            "TEST_DATA": str(forward),
            "TEST_GENERATION": str(generation),
            "TEST_RUNTIME_ENV_ROOT": str(runtime_env_root),
            "LOCAL_DATABASE_URL": database_url,
        }
        cases = (
            ("refusal", REMOVED_BOARDS, "", 65, REMOVED_BOARDS),
            ("allowance", REMOVED_BOARDS, str(REMOVED_BOARDS), 0, REMOVED_BOARDS),
            ("matching", 0, "", 0, 0),
        )
        for caller, harness in harnesses.items():
            for label, removed, allowance, expected_status, expected_disables in cases:
                database.seed(removed)
                enabled = database.enabled()
                result = subprocess.run(
                    [bash, "-c", harness],
                    capture_output=True,
                    text=True,
                    timeout=180,
                    env={**environment, "TEST_ALLOWANCE": allowance},
                    check=False,
                )
                context = (
                    f"{caller}/{label}: status {result.returncode}\n"
                    f"{result.stdout}\n{result.stderr}"
                )
                assert result.returncode == expected_status, context
                events = check_events(result.stdout)
                assert len(events) == 1, context
                event = events[0]
                assert event["engine"] == "go", context
                assert event["enabled_boards"] == enabled, context
                assert event["board_disables"] == expected_disables, context
                assert event["allowance"] == int(allowance or 0), context
                assert event["refused"] is (expected_status == 65), context
                if expected_status == 65:
                    assert (
                        f"registry sync refused: it would disable {REMOVED_BOARDS} enabled boards, "
                        "above the limit of 25" in result.stderr
                    ), context
                    assert (
                        f"run: {CALLERS[caller]} -f allow_board_disables={REMOVED_BOARDS}"
                        in result.stderr
                    ), context
                assert database.enabled() == enabled, context
                assert list(runtime_env_root.iterdir()) == [], context
                print(
                    f"{caller} {label}: exit {result.returncode} "
                    + json.dumps(event, sort_keys=True)
                )
    database.psql("postgres", f"DROP DATABASE IF EXISTS {database.name};")


if __name__ == "__main__":
    main()
