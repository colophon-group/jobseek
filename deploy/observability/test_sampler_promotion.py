#!/usr/bin/env python3
"""Regression tests for a sampler replacement during live PostgreSQL reads."""

from __future__ import annotations

import importlib.util
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location(
    "jobseek_host_observability", HERE.parents[1] / "scripts/jobseek-host-observability.py"
)
assert SPEC is not None and SPEC.loader is not None
sampler = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sampler)


class SamplerPromotionTests(unittest.TestCase):
    def test_database_statement_deadline_precedes_client_deadline(self) -> None:
        result = subprocess.CompletedProcess([], 0, stdout="1\n")
        with patch.object(sampler, "_run", return_value=result) as run:
            self.assertEqual(sampler._postgresql_query("postgres", "SELECT 1"), "1")
        argv = run.call_args.args[0]
        self.assertEqual(argv[4:7], ["--env", "PGOPTIONS=-c statement_timeout=55000", "postgres"])
        self.assertEqual(run.call_args.kwargs, {"timeout": 60})

    def test_replacement_waits_for_old_sampler_connections(self) -> None:
        with (
            patch.object(sampler, "_postgresql_query", side_effect=["2", "0"]) as query,
            patch.object(sampler.time, "sleep") as sleep,
        ):
            sampler._wait_for_postgresql_sampler()
        self.assertEqual(query.call_count, 2)
        container, sql = query.call_args.args
        self.assertEqual(container, "postgres")
        self.assertIn("application_name = 'jobseek:host-observability'", sql)
        self.assertIn("pid <> pg_backend_pid()", sql)
        self.assertEqual(query.call_args.kwargs, {"timeout": 10})
        sleep.assert_called_once_with(3)

    def test_installer_verifies_new_sample_before_resuming_timer(self) -> None:
        install = (HERE / "install-host.sh").read_text().split("install_surface() {", 1)[1]
        landmarks = (
            'for unit in jobseek-host-observability.timer jobseek-host-observability.service',
            'systemctl stop "$unit"',
            '"${REPO_ROOT}/scripts/jobseek-host-observability.py" "$SAMPLER"',
            'Alloy did not become ready on loopback',
            '--wait-for-postgresql-sampler',
            'systemctl start jobseek-host-observability.service',
            'systemctl enable --now jobseek-host-observability.timer jobseek-docker-gc.timer',
        )
        positions = [install.index(landmark) for landmark in landmarks]
        self.assertEqual(positions, sorted(positions))


if __name__ == "__main__":
    unittest.main()
