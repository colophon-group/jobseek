from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/postgresql-operational-preflight.py"
SPEC = importlib.util.spec_from_file_location("postgresql_operational_preflight", SCRIPT)
assert SPEC and SPEC.loader
preflight = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(preflight)


def healthy() -> dict[str, float]:
    return {
        "sampler_age_seconds": 30,
        "ready": 1,
        "data_free_ratio": 0.40,
        "repository_free_ratio": 0.60,
        "emergency_reserve_bytes": 2_147_483_648,
        "backup_attempt_success": 1,
        "backup_age_seconds": 3_600,
        "archive_failures_1h": 0,
    }


def test_validate_accepts_recovered_postgresql_contract() -> None:
    preflight.validate(healthy())


def test_filesystem_ratios_select_only_canonical_mounts() -> None:
    for name, mountpoint in (
        ("data_free_ratio", "/mnt/HC_Volume_105256309"),
        ("repository_free_ratio", "/mnt/jobseek-postgresql-backups"),
    ):
        query = preflight.QUERIES[name]
        assert query.count(f'mountpoint="{mountpoint}"') == 2
        assert "max(" not in query


@pytest.mark.parametrize("values", ([], [{"value": [1234, "0.6"]}] * 2))
def test_missing_or_ambiguous_filesystem_has_attributable_error(values: list) -> None:
    payload = {"status": "success", "data": {"result": values}}
    with pytest.raises(preflight.PreflightError, match="data_free_ratio returned"):
        preflight._scalar(payload, "data_free_ratio")


@pytest.mark.parametrize(
    ("field", "value", "message"),
    (
        ("ready", 0, "not ready"),
        ("data_free_ratio", 0.14, "data Volume"),
        ("repository_free_ratio", 0.19, "backup repository"),
        ("emergency_reserve_bytes", 0, "emergency recovery reserve"),
        ("backup_attempt_success", 0, "backup attempt failed"),
        ("backup_age_seconds", 129_601, "backup is stale"),
        ("archive_failures_1h", 1, "archive failure"),
        ("data_free_ratio", float("nan"), "missing or non-finite"),
    ),
)
def test_validate_blocks_unsafe_mutation(field: str, value: float, message: str) -> None:
    values = healthy()
    values[field] = value

    with pytest.raises(preflight.PreflightError, match=message):
        preflight.validate(values)
