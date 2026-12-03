"""Exercise ingress staging, listener recovery, and installed feed audit checks."""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
TRANSPORT = ROOT / "deploy/networking/run-remote.sh"
WORKFLOW = ROOT / ".github/workflows/deploy-hetzner-ingress.yml"


class IngressStageOrderTests(unittest.TestCase):
    def test_data_services_finish_before_crawler_stage(self):
        job = WORKFLOW.read_text().split("  host-stage-or-audit:\n", 1)[1]
        job = job.split("\n  provider-audit-conformance:", 1)[0]
        self.assertNotIn("strategy:", job)
        self.assertNotIn("matrix.", job)
        self.assertLess(
            job.index("Stage PostgreSQL host policy"), job.index("Stage Typesense host policy")
        )
        self.assertLess(
            job.index("Stage Typesense host policy"), job.index("Stage crawler host policy")
        )
        self.assertEqual(job.count("failure() && inputs.action == 'apply'"), 3)
        self.assertEqual(job.count("!cancelled() && inputs.action == 'audit'"), 3)

    def exercise_recovery(self, available_after, clock):
        source = TRANSPORT.read_text().split("<<'NATIVE_LISTENER_RECOVERY'", 1)[1]
        source = source.split("\nNATIVE_LISTENER_RECOVERY", 1)[0]
        probes = []

        def connect(address, *, timeout):
            self.assertEqual(address[0], "127.0.0.1")
            self.assertEqual(timeout, 0.25)
            probes.append(address[1])
            if clock[0] < available_after:
                raise ConnectionRefusedError
            return nullcontext()

        def sleep(seconds):
            self.assertGreater(seconds, 0)
            self.assertLessEqual(seconds, 1)
            clock[0] += seconds

        with patch.dict(
            sys.modules,
            {
                "socket": SimpleNamespace(create_connection=connect),
                "time": SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep),
            },
        ):
            exec(compile(source, "native-listener-recovery", "exec"), {})
        return probes

    def test_immediate_and_delayed_recovery_probe_all_required_ports(self):
        for delay in (0.0, 3.0, 89.0):
            with self.subTest(delay=delay):
                clock = [0.0]
                self.assertEqual(set(self.exercise_recovery(delay, clock)), {9093, 9094, 9104})
                self.assertEqual(clock[0], delay)

    def test_recovery_has_a_90_second_deadline(self):
        clock = [0.0]
        with self.assertRaisesRegex(SystemExit, "did not recover within 90 seconds"):
            self.exercise_recovery(float("inf"), clock)
        self.assertEqual(clock[0], 90)

    def test_recovery_does_not_replace_strict_conformance_or_error_trap(self):
        stage = TRANSPORT.read_text().split("<<'REMOTE_STAGE'", 1)[1].split("\nREMOTE_STAGE", 1)[0]
        recovered = stage.index("NATIVE_LISTENER_RECOVERY\nfi")
        conformance = stage.rindex("--require-enforced")
        self.assertLess(recovered, conformance)
        self.assertLess(conformance, stage.index("trap - ERR EXIT", recovered))


class FeedRoleAuditTests(unittest.TestCase):
    def test_feed_role_transfer_makes_executable_sources_private_without_changing_bytes(self):
        source = TRANSPORT.read_text(encoding="utf-8")
        transfer = source.split("\nREMOTE_FEED_PREPARE\n", 1)[1].split("\n\n  remote 5h", 1)[0]
        paths = {
            "installer": "deploy/networking/justup-feed-readonly-role.py",
            "conformance": "scripts/jobseek-ingress-conformance.py",
            "drill": "deploy/backups/postgresql/restore-drill.sh",
        }
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as target:
            stage, checkout = Path(target), Path(directory)
            for name in paths.values():
                path = checkout / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(name.encode())
                path.chmod(0o755)
            assignments = "\n".join(f"{key}={shlex.quote(value)}" for key, value in paths.items())
            transfer = transfer.replace("/var/lib/jobseek-ingress/feed-role-staging/$stage_id", str(stage))
            script = f'set -euo pipefail\n{assignments}\nremote() {{ shift; bash -c "$1"; }}\n{transfer}'
            result = subprocess.run(
                ["bash", "-c", script],
                cwd=checkout,
                capture_output=True,
                text=True,
                env={**os.environ, "LC_ALL": "C"},
                timeout=5,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            for file in stage.rglob("*"):
                self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o700 if file.is_dir() else 0o600)
            for name in paths.values():
                self.assertEqual((stage / name).read_bytes(), name.encode())

    def test_only_the_exact_safe_helper_reaches_the_database_audit(self):
        source = TRANSPORT.read_text(encoding="utf-8")
        remote = source.split("<<'REMOTE_FEED_AUDIT'\n", 1)[1].split(
            "\nREMOTE_FEED_AUDIT", 1
        )[0]
        remote = remote.replace("== 0:0:700", f"== {os.getuid()}:{os.getgid()}:700")
        if sys.platform == "darwin":
            remote = remote.replace("stat -c '%u:%g:%a' --", "stat -f '%u:%g:%Lp'")
        if shutil.which("sha256sum") is None:
            remote = remote.replace("sha256sum", "shasum -a 256")
        exact = (
            b"import sys\nassert sys.argv[1:] == ['audit']\nprint('audit executed')\n"
        )
        expected = hashlib.sha256(exact).hexdigest()
        cases = {
            "missing": "installed helper is missing",
            "symlink": "installed helper is not a regular file",
            "unsafe": "installed helper owner, group or permissions are unsafe",
            "different": "installed helper differs from the reviewed main revision",
            "exact": None,
        }
        for case, failure in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                helper = Path(temp) / "installed-helper"
                test_script = remote.replace(
                    "/usr/local/sbin/jobseek-justup-feed-role", shlex.quote(str(helper))
                )
                if case == "symlink":
                    helper.symlink_to(Path(temp) / "absent-target")
                elif case != "missing":
                    helper.write_bytes(
                        exact if case != "different" else b"print('changed helper')\n"
                    )
                    helper.chmod(0o755 if case == "unsafe" else 0o700)
                result = subprocess.run(
                    ["bash", "-s", "--", expected],
                    input=test_script,
                    text=True,
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
                if failure is None:
                    self.assertEqual(
                        (result.returncode, result.stdout, result.stderr),
                        (0, "audit executed\n", ""),
                    )
                else:
                    self.assertEqual((result.returncode, result.stdout), (1, ""))
                    self.assertEqual(
                        result.stderr, f"Justup feed role audit: {failure}\n"
                    )


class ColdMountRouteTests(unittest.TestCase):
    def test_workflow_routes_only_main_to_postgresql(self):
        workflow = WORKFLOW.read_text()
        job = workflow.split("\n  mount-postgresql-cold-storage:\n", 1)[1]
        job = job.split("\n  feed-role-maintenance:", 1)[0]
        ordinary = workflow.split("\n  control-plane-audit:\n", 1)[1]
        ordinary = ordinary.split("\n  host-stage-or-audit:", 1)[0]
        self.assertIn(
            "github.ref == 'refs/heads/main' && inputs.action == 'mount-cold'", job
        )
        self.assertIn("environment: production", job)
        self.assertIn("needs: validate", job)
        self.assertIn("scripts/manage-hetzner-ingress.py audit", job)
        self.assertNotIn("scripts/manage-hetzner-ingress.py apply", job)
        self.assertNotIn("psql", job)
        self.assertIn("mount-cold\n          postgresql\n", job)
        self.assertIn("inputs.action != 'mount-cold'", ordinary)

    def test_transport_binds_the_single_payload_to_current_main(self):
        sha = "a" * 40
        with tempfile.TemporaryDirectory() as directory:
            temporary = Path(directory)
            binary_dir = temporary / "bin"
            binary_dir.mkdir()
            trace = temporary / "trace"
            stage_reads = temporary / "main-check"
            source = temporary / "from-commit"
            artifact = temporary / "deploy/networking/harden-postgresql.sh"
            artifact.parent.mkdir(parents=True)
            artifact.write_bytes(b'#!/bin/bash\nprintf "fixture only\\n"\n')
            source.write_bytes(artifact.read_bytes())
            for name, body in {
                "ssh-keygen": '#!/bin/sh\nprintf "synthetic host pin\\n"\n',
                "timeout": '#!/bin/sh\nshift 4\nexec "$@"\n',
                "ssh": """#!/bin/bash
set -eu
[[ "$*" == *'StrictHostKeyChecking=yes'* && "$*" == *'root@postgres.invalid'* ]]
command="${!#}"
printf '%s\\n' "$command" >> "$TRACE"
if [[ "${SSH_FAILURE:-}" == "$command" ]]; then
  exit 13
fi
if [[ "$command" == 'set -euC;'* ]]; then
  cmp -s - "$FROM_COMMIT"
else
  cat >/dev/null
fi
""",
                "git": """#!/bin/sh
case "$1" in
  rev-parse) printf '%s\\n' "$GITHUB_SHA" ;;
  ls-remote)
    if [ "${MOVE_AFTER_TRANSFER:-}" = true ] && [ -e "$MAIN_CHECK" ]; then
      printf '%040d\\trefs/heads/main\\n' 0
    else
      touch "$MAIN_CHECK"
      printf '%s\\trefs/heads/main\\n' "$GITHUB_SHA"
    fi ;;
  show)
    test "$2" = "$GITHUB_SHA:deploy/networking/harden-postgresql.sh" &&
      cat "$FROM_COMMIT" ;;
  *) exit 21 ;;
esac
""",
            }.items():
                command = binary_dir / name
                command.write_text(body)
                command.chmod(0o700)
            if shutil.which("sha256sum") is None:
                command = binary_dir / "sha256sum"
                command.write_text('#!/bin/sh\nexec shasum -a 256 "$@"\n')
                command.chmod(0o700)
            env = {
                **os.environ,
                "PATH": f"{binary_dir}:{os.environ['PATH']}",
                "GITHUB_REF": "refs/heads/main",
                "GITHUB_SHA": sha,
                "LC_ALL": "C",
                "TARGET_HOST": "postgres.invalid",
                "SSH_PRIVATE_KEY": "synthetic key",
                "SSH_KNOWN_HOSTS": "synthetic host pin",
                "RUNNER_TEMP": directory,
                "TRACE": str(trace),
                "FROM_COMMIT": str(source),
                "MAIN_CHECK": str(stage_reads),
            }

            def run(role="postgresql", minimum="4294967296", **override):
                crawler_host = override.pop("crawler_host", "10.0.0.1")
                token = override.pop("token", f"{sha}-123-1")
                trace.unlink(missing_ok=True)
                stage_reads.unlink(missing_ok=True)
                return subprocess.run(
                    [
                        "bash",
                        str(TRANSPORT),
                        "mount-cold",
                        role,
                        sha,
                        token,
                        crawler_host,
                        "10.0.0.2",
                        minimum,
                    ],
                    cwd=temporary,
                    env={**env, **override},
                    text=True,
                    capture_output=True,
                    timeout=10,
                    check=False,
                )

            accepted = run()
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            commands = trace.read_text().splitlines()
            digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
            self.assertEqual(len(commands), 3)
            self.assertEqual(commands[0], f"bash -s -- '{sha}-123-1'")
            self.assertEqual(
                commands[1],
                "set -euC; umask 077; cat > "
                f"'/var/lib/jobseek-ingress/staging/{sha}-123-1/harden-postgresql.sh'",
            )
            self.assertEqual(
                commands[2],
                f"bash -s -- '{sha}-123-1' '10.0.0.1' '10.0.0.2' '4294967296' '{digest}'",
            )
            for rejected in (
                {"role": "typesense"},
                {"minimum": ""},
                {"minimum": "10;echo untrusted"},
                {"crawler_host": "10.;echo untrusted"},
                {"token": f"{sha}-123;echo untrusted"},
                {"GITHUB_REF": "refs/heads/development"},
            ):
                with self.subTest(rejected=rejected):
                    self.assertNotEqual(run(**rejected).returncode, 0)
                    self.assertFalse(trace.exists())

            for index in range(len(commands)):
                with self.subTest(failing_connection=index):
                    self.assertEqual(run(SSH_FAILURE=commands[index]).returncode, 13)
                    self.assertEqual(
                        trace.read_text().splitlines(), commands[: index + 1]
                    )

            moved = run(MOVE_AFTER_TRANSFER="true")
            self.assertNotEqual(moved.returncode, 0)
            self.assertEqual(trace.read_text().splitlines(), commands[:2])
            artifact.write_text("local changes")
            self.assertNotEqual(run().returncode, 0)
            self.assertFalse(trace.exists())

    def test_remote_check_rejects_tampered_artifact_before_mount(self):
        script = TRANSPORT.read_text().split("<<'REMOTE_COLD_MOUNT'", 1)[1]
        script = script.split("\n", 1)[1].split("\nREMOTE_COLD_MOUNT", 1)[0]
        with tempfile.TemporaryDirectory() as directory:
            temporary = Path(directory)
            stage_id = "a" * 40 + "-123-1"
            root = temporary / "ingress"
            stage = root / "staging" / stage_id
            stage.mkdir(parents=True)
            for folder in (root, stage.parent, stage):
                folder.chmod(0o700)
            installed = temporary / "installed"
            artifact = stage / "harden-postgresql.sh"
            script = script.replace("/var/lib/jobseek-ingress", str(root))
            script = script.replace(
                "/usr/local/sbin/jobseek-postgresql-network", str(installed)
            )
            script = script.replace("0:0:", f"{os.getuid()}:{os.getgid()}:")
            if sys.platform == "darwin":
                script = script.replace("stat -c '%u:%g:%a' --", "stat -f '%u:%g:%Lp'")
            if shutil.which("sha256sum") is None:
                script = script.replace("sha256sum", "shasum -a 256")
            payload = (
                "#!/bin/bash\nset -euo pipefail\n"
                '[[ "$*" == "mount-cold 4294967296" ]]\n'
                '[[ "$JOBSEEK_CRAWLER_PRIVATE_IP" == "10.0.0.1" ]]\n'
                '[[ "$JOBSEEK_POSTGRES_PRIVATE_IP" == "10.0.0.2" ]]\n'
                f'install -m 0755 "$0" {shlex.quote(str(installed))}\n'
            ).encode()
            digest = hashlib.sha256(payload).hexdigest()

            def execute():
                return subprocess.run(
                    [
                        "bash",
                        "-s",
                        "--",
                        stage_id,
                        "10.0.0.1",
                        "10.0.0.2",
                        "4294967296",
                        digest,
                    ],
                    input=script,
                    text=True,
                    capture_output=True,
                    timeout=8,
                    check=False,
                )

            artifact.write_bytes(payload + b'printf "tampered"\n')
            artifact.chmod(0o600)
            self.assertNotEqual(execute().returncode, 0)
            self.assertFalse(installed.exists())
            artifact.write_bytes(payload)
            artifact.chmod(0o644)
            self.assertNotEqual(execute().returncode, 0)
            self.assertFalse(installed.exists())
            artifact.chmod(0o600)
            restored = execute()
            self.assertEqual(restored.returncode, 0, restored.stderr)
            self.assertEqual(installed.read_bytes(), payload)
            self.assertFalse(stage.exists())


if __name__ == "__main__":
    unittest.main()
