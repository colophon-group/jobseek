"""Exercise restore pressure cleanup without Docker, databases or large files."""

from __future__ import annotations

import importlib.util
import os
import shlex
import signal
import subprocess
import time
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
DRILL = ROOT / "deploy/backups/postgresql/restore-drill.sh"


class RestoreHeadroomTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.trace = self.base / "docker.trace"
        self.available = self.base / "available"
        self.available.write_text(str(20 * 1024**3))
        self.env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "TEST_AVAILABLE": str(self.available),
            "TEST_TRACE": str(self.trace),
        }
        for name, body in {
            "python3": (
                '#!/bin/sh\n'
                'available="$(cat "$TEST_AVAILABLE")"\n'
                'printf "%s %s\\n" "$available" "${TEST_PHYSICAL_AVAILABLE:-$available}"\n'
            ),
            "docker": """#!/bin/sh
printf '%s\\n' "$*" >> "$TEST_TRACE"
case "$1 $2" in
  'container inspect') exit 1 ;;
  'run --rm')
    data=
    for value do
      case "$value" in *:/restore) data=${value%:/restore} ;; esac
    done
    if [ -n "${TEST_MAP_LINK:-}" ]; then
      mkdir "$data/pg_tblspc"
      ln -s "$TEST_MAP_LINK" "$data/pg_tblspc/16384"
    fi
    exit "${TEST_LOADER_EXIT:-0}" ;;
  'exec '*)
    case "$*" in
      *current_setting*) echo '16.13|f|off' ;;
      *pg_tablespace_location*) echo "$TEST_MAP_LINK" ;;
      *pg_is_in_recovery*) echo f ;;
    esac ;;
esac
exit 0
""",
            "mountpoint": "#!/bin/sh\nexit 0\n",
            "findmnt": "#!/bin/sh\necho cifs\n",
            "install": '#!/bin/sh\nfor value do case "$value" in /*) mkdir -p -- "$value";; esac; done\n',
            "timeout": '#!/bin/sh\nshift 3\nexec "$@"\n',
        }.items():
            path = self.bin / name
            path.write_text(body)
            path.chmod(0o700)
        source = DRILL.read_text()
        self.functions = source.split("scratch_headroom_ok()", 1)[1]
        self.functions = "scratch_headroom_ok()" + self.functions.split("\ntrap cleanup EXIT", 1)[0]
        self.data = self.base / "run"
        self.spool = self.base / "run-spool"
        self.cold = self.base / "run-cold"
        self.data.mkdir()
        self.spool.mkdir()
        self.cold.mkdir()
        self.failure = self.base / "run-headroom-failed"
        variables = {
            "BASE_DIR": self.base,
            "DATA_DIR": self.data,
            "SPOOL_DIR": self.spool,
            "COLD_DIR": self.cold,
            "COLD_DIR_CREATED": 1,
            "PHYSICAL_DIR": "",
            "cold_size": 4096,
            "HEADROOM_FAILURE": self.failure,
            "RESTORE_CONTAINER": "jobseek-postgresql-restore-load-test",
            "CONTAINER": "jobseek-postgresql-restore-test",
            "HEADROOM_WATCH_PID": "",
            "HEADROOM_STOP_BYTES": 10 * 1024**3,
            "KEEP_FAILED": "true",
        }
        self.setup = "\n".join(f"{k}={shlex.quote(str(v))}" for k, v in variables.items())

    def run_shell(self, body):
        return subprocess.run(
            ["bash", "-c", "set -euo pipefail\n" + self.setup + "\n" + self.functions + "\n" + body],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )

    def test_headroom_threshold_and_unavailable_measurement(self):
        self.assertEqual(self.run_shell("require_headroom").returncode, 0)
        for value in (str(9 * 1024**3), "not-a-number"):
            with self.subTest(value=value):
                self.available.write_text(value)
                self.assertNotEqual(self.run_shell("require_headroom").returncode, 0)

    def test_memory_limit_applies_to_both_phases_and_loader_failure_stops(self):
        config = self.base / "config"
        config.mkdir()
        (config / "pgbackrest.conf").write_text("synthetic\n")
        env = {
            **self.env,
            "JOBSEEK_POSTGRES_BACKUP_CONFIG": str(config),
            "JOBSEEK_POSTGRES_RESTORE_DRILL_DIR": str(self.base),
            "JOBSEEK_POSTGRES_RESTORE_KEEP_FAILED": "false",
        }
        label = "20261118-010000F"
        cases = (
            (["--backup-consistency", label], 0, ["--type=immediate", "--target-action=promote", f"--set={label}"]),
            ([label], 137, [f"--set={label}"]),
            ([], 0, []),
        )
        for drill_args, loader_exit, recovery_args in cases:
            with self.subTest(drill_args=drill_args, loader_exit=loader_exit):
                self.trace.unlink(missing_ok=True)
                result = subprocess.run(
                    ["bash", str(DRILL), *drill_args],
                    env={**env, "TEST_LOADER_EXIT": str(loader_exit)},
                    capture_output=True,
                    text=True,
                    timeout=8,
                    check=False,
                )
                self.assertEqual(result.returncode, loader_exit, result.stderr)
                launches = [line.split() for line in self.trace.read_text().splitlines() if line.startswith("run ")]
                expected_phases = ["--rm"] if loader_exit else ["--rm", "--detach"]
                self.assertEqual([args[1] for args in launches], expected_phases)
                self.assertEqual(launches[0][launches[0].index("--pg1-path=/restore") + 1 :], [*recovery_args, "restore"])
                for args in launches:
                    self.assertEqual(args[args.index("--memory") + 1], "4g")
                    self.assertEqual(args[args.index("--network") + 1], "none")
                self.assertEqual(list(self.base.glob("20*")), [])

    def test_sized_archive_restore_keeps_both_phases_in_the_same_scratch_bind(self):
        config = self.base / "config"
        config.mkdir()
        (config / "pgbackrest.conf").write_text("synthetic\n")
        cold_target = "/restore-cold/jobseek_posting_archive"
        env = {
            **self.env,
            "JOBSEEK_POSTGRES_BACKUP_CONFIG": str(config),
            "JOBSEEK_POSTGRES_RESTORE_DRILL_DIR": str(self.base),
            "TEST_MAP_LINK": cold_target,
            "JOBSEEK_POSTGRES_RESTORE_RUN_ID": "20261118T010000Z729",
        }
        result = subprocess.run(
            ["bash", str(DRILL), "--tablespace-restore", "4096", "--backup-consistency", "20261118-010000F"],
            env=env,
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        launches = [line.split() for line in self.trace.read_text().splitlines() if line.startswith("run ")]
        self.assertEqual([args[1] for args in launches], ["--rm", "--detach"])
        binds = [args[args.index("--mount") + 1] for args in launches]
        self.assertEqual(binds[0], binds[1])
        for phase in launches:
            label = phase[phase.index("--label") + 1]
            self.assertEqual(label, "org.jobseek.postgresql.restore-run=20261118T010000Z729")
        self.assertRegex(binds[0], rf"^type=bind,src={self.base}/[^,]+-cold,dst={cold_target}$")
        self.assertIn(f"--tablespace-map=jobseek_posting_archive={cold_target}", launches[0])
        self.assertIn("--type=immediate", launches[0])
        self.assertNotIn("--tablespace-map", " ".join(launches[1]))
        self.assertEqual(list(self.base.glob("20*")), [])

        self.trace.unlink()
        wrong_mapping = subprocess.run(
            ["bash", str(DRILL), "--tablespace-restore", "4096", "20261118-010000F"],
            env={**env, "TEST_MAP_LINK": "/production"},
            capture_output=True, text=True, timeout=8, check=False,
        )
        self.assertNotEqual(wrong_mapping.returncode, 0)
        self.assertIn("outside the isolated archive mount", wrong_mapping.stderr)
        self.assertNotIn("run --detach", self.trace.read_text())

        for restore_bytes, physical_available in ((13 * 1024**3, 20 * 1024**3), (4096, 9 * 1024**3)):
            with self.subTest(restore_bytes=restore_bytes, physical_available=physical_available):
                self.trace.unlink()
                insufficient = subprocess.run(
                    ["bash", str(DRILL), "--tablespace-restore", str(restore_bytes), "20261118-010000F"],
                    env={**env, "TEST_PHYSICAL_AVAILABLE": str(physical_available)},
                    capture_output=True, text=True, timeout=8, check=False,
                )
                self.assertNotEqual(insufficient.returncode, 0)
                self.assertIn("exceeds available scratch capacity", insufficient.stderr)
                self.assertNotIn("run --rm", self.trace.read_text())

    def test_pressure_watch_removes_only_owned_containers_including_phase_race(self):
        result = self.run_shell(
            'watch_headroom &\nHEADROOM_WATCH_PID=$!\n'
            'sleep 0.1\ntest ! -e "$HEADROOM_FAILURE"\n'
            'printf "0\\n" > "$TEST_AVAILABLE"\n'
            # A second removal catches a container created after the first check.
            'for _ in {1..100}; do\n'
            '  if [[ -e "$TEST_TRACE" ]] && [[ $(wc -l < "$TEST_TRACE") -ge 2 ]]; then break; fi\n'
            '  sleep 0.03\ndone\n'
            'kill "$HEADROOM_WATCH_PID"\nwait "$HEADROOM_WATCH_PID" || true\n'
            'test -e "$HEADROOM_FAILURE"\n'
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        commands = self.trace.read_text().splitlines()
        self.assertGreaterEqual(len(commands), 2)
        self.assertEqual(set(commands), {
            "rm -f jobseek-postgresql-restore-load-test jobseek-postgresql-restore-test"
        })

    def test_pressure_failure_cleans_scratch_even_when_debug_retention_requested(self):
        self.failure.touch()
        result = self.run_shell("true\ncleanup")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.data.exists())
        self.assertFalse(self.spool.exists())
        self.assertFalse(self.failure.exists())
        self.assertFalse(self.cold.exists())
        self.assertNotIn("drill passed", result.stdout)

    def test_marker_write_failure_still_stops_and_fails_closed_after_space_recovers(self):
        self.available.write_text("not-a-number")
        result = self.run_shell(
            'HEADROOM_FAILURE="$BASE_DIR/absent-parent/marker"\n'
            'watch_headroom &\nHEADROOM_WATCH_PID=$!\n'
            'for _ in {1..100}; do\n'
            '  [[ ! -s "$TEST_TRACE" ]] || break\n  sleep 0.03\ndone\n'
            'test -s "$TEST_TRACE"\n'
            'test ! -e "$HEADROOM_FAILURE"\n'
            # A recovered measurement cannot erase the watcher failure.
            f'printf "{20 * 1024**3}\\n" > "$TEST_AVAILABLE"\n'
            'true\ncleanup\n'
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "rm -f jobseek-postgresql-restore-load-test jobseek-postgresql-restore-test",
            self.trace.read_text().splitlines(),
        )
        self.assertFalse(self.data.exists())
        self.assertFalse(self.spool.exists())

    def test_other_failure_keeps_requested_debug_data_with_healthy_space(self):
        result = self.run_shell("set +e\nfalse\ncleanup")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.data.exists())
        self.assertFalse(self.spool.exists())

    def test_role_drill_rejects_inherited_paths_and_shell_startup_environment(self):
        path = ROOT / "deploy/networking/justup-feed-readonly-role.py"
        spec = importlib.util.spec_from_file_location("restore_role_contract", path)
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: module}):
            spec.loader.exec_module(module)
            process = Mock()
            process.wait.return_value = 0
            with patch.dict(os.environ, {
                "JOBSEEK_POSTGRES_RESTORE_DRILL_DIR": "/unexpected-scratch",
                "JOBSEEK_POSTGRES_BACKUP_IMAGE": "unexpected-image",
                "JOBSEEK_POSTGRES_BACKUP_CONFIG": "/unexpected-config",
                "BASH_ENV": "/unexpected-startup",
            }), patch.object(module.subprocess, "Popen", return_value=process) as popen:
                module.run_restore_drill(Path("/reviewed/drill"), "exact-label", 9)
            kwargs = popen.call_args.kwargs
            self.assertEqual(popen.call_args.args[0], (
                "/bin/bash", "/reviewed/drill", "--backup-consistency", "exact-label",
            ))
            self.assertEqual(kwargs["env"], {
                "PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "TZ": "UTC",
                "HOME": "/nonexistent", "JOBSEEK_POSTGRES_RESTORE_KEEP_FAILED": "false",
            })
            self.assertEqual(kwargs["pass_fds"], (9,))

    def test_compressed_role_drill_forwards_only_lock_and_fixed_flags(self):
        path = ROOT / "deploy/networking/justup-feed-readonly-role.py"
        spec = importlib.util.spec_from_file_location("compressed_restore_contract", path)
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: module}):
            spec.loader.exec_module(module)
        child = Mock()
        child.wait.return_value = 0
        with (
            patch.dict(os.environ, {"JOBSEEK_POSTGRES_RESTORE_DRILL_DIR": "/unexpected-scratch"}),
            patch.object(module.subprocess, "Popen", return_value=child) as popen,
        ):
            module.run_restore_drill(
                Path("/reviewed/drill"), "exact-label", 9,
                archive_bytes=61817360384, compressed_scratch=True,
            )
        self.assertEqual(
            popen.call_args.args[0],
            (
                "/bin/bash", "/reviewed/drill", "--compressed-scratch",
                "--tablespace-restore", "61817360384", "--backup-consistency", "exact-label",
            ),
        )
        self.assertEqual(popen.call_args.kwargs["pass_fds"], (9,))
        self.assertEqual(popen.call_args.kwargs["env"]["JOBSEEK_POSTGRES_RESTORE_LOCK_FD"], "9")
        self.assertNotIn("JOBSEEK_POSTGRES_RESTORE_DRILL_DIR", popen.call_args.kwargs["env"])
        child.wait.assert_called_with(timeout=4 * 60 * 60)

    def test_role_drill_keeps_shutdown_signals_deliverable_in_children(self):
        path = ROOT / "deploy/networking/justup-feed-readonly-role.py"
        spec = importlib.util.spec_from_file_location("restore_signal_contract", path)
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: module}):
            spec.loader.exec_module(module)
        drill = self.base / "verify-signal-mask.sh"
        drill.write_text(
            "python3 - <<'PYTHON'\n"
            "import signal\n"
            "blocked = signal.pthread_sigmask(signal.SIG_BLOCK, [])\n"
            "shutdown = {signal.SIGTERM, signal.SIGINT, signal.SIGHUP}\n"
            "raise SystemExit(bool(blocked & shutdown))\n"
            "PYTHON\n"
        )
        with self.available.open() as lock:
            module.run_restore_drill(drill, "exact-label", lock.fileno())


class CompressedRestoreTests(unittest.TestCase):
    def setUp(self):
        source = DRILL.read_text().split("<<'COMPRESSED_RESTORE'\n", 1)[1]
        source = source.split("\ntry:\n    restore_compressed(sys.argv", 1)[0]
        source = source.replace("metadata.st_uid == 0", f"metadata.st_uid == {os.getuid()}")
        self.namespace = {}
        exec(compile(source, str(DRILL), "exec"), self.namespace)
        parent = tempfile.TemporaryDirectory()
        self.addCleanup(parent.cleanup)
        self.root = Path(parent.name).resolve()
        self.namespace["ROOT"] = self.root
        self.namespace["root_free"] = lambda: 60 * 2**30
        self.namespace["memory_free"] = lambda: 6 * 2**30
        self.namespace["protected_backup_lock"] = lambda: 9

    def test_known_mount_is_checked_and_removed_before_receipt_can_succeed(self):
        for remain_attached in (False, True):
            with self.subTest(remain_attached=remain_attached):
                events = []
                child = Mock()
                child.poll.return_value = 0
                child.returncode = 0
                loop = "/dev/loop17"
                mounted = False

                def fake_run(command, *args, check=True, timeout=30):
                    nonlocal mounted
                    path = Path(command)
                    events.append((path.name, *args))
                    if path.name == "losetup" and args[0] == "--find":
                        return loop
                    if path.name == "mount":
                        mounted = True
                    if path.name == "findmnt":
                        return loop if mounted else ""
                    if path.name == "umount":
                        (Path(args[0]) / "restore-drills").rmdir()
                        mounted = False
                    if path.name == "losetup" and args[0] == "--list":
                        return loop if remain_attached else ""
                    return ""

                self.namespace["run"] = fake_run
                with (
                    patch("os.geteuid", return_value=0),
                    patch("os.cpu_count", return_value=4),
                    patch("os.umask"),
                    patch("signal.signal"),
                    patch("time.sleep"),
                    patch("subprocess.Popen", return_value=child) as popen,
                ):
                    args = ["/reviewed/drill", "--tablespace-restore", "61817360384", "exact-label"]
                    if remain_attached:
                        with self.assertRaisesRegex(RuntimeError, "still attached"):
                            self.namespace["restore_compressed"](args)
                        retained = list(self.root.glob("*/scratch.btrfs"))
                        self.assertEqual(len(retained), 1)
                    else:
                        self.namespace["restore_compressed"](args)
                        self.assertEqual(list(self.root.iterdir()), [])
                    self.assertEqual(popen.call_args.args[0][-len(args):], args)
                    env = popen.call_args.kwargs["env"]
                    self.assertEqual(popen.call_args.kwargs["pass_fds"], (9,))
                    self.assertTrue(popen.call_args.kwargs["start_new_session"])
                    self.assertRegex(env["JOBSEEK_POSTGRES_RESTORE_RUN_ID"], r"^\d{8}T\d{6}Z\d+$")
                    self.assertEqual(env["JOBSEEK_POSTGRES_RESTORE_PHYSICAL_DIR"], str(self.root))
                    self.assertEqual(env["JOBSEEK_POSTGRES_RESTORE_LIMIT_CPU"], "true")
                    detach = events.index(("losetup", "-d", loop))
                    self.assertEqual(events[detach + 1][0:2], ("losetup", "--list"))

    def test_group_escalation_is_bounded_and_never_kills_only_the_leader(self):
        child = Mock(pid=43000)
        child.poll.return_value = None
        child.wait.side_effect = [subprocess.TimeoutExpired("restore", 30), 137]
        with patch("os.killpg") as killpg:
            self.namespace["stop"](child)
        self.assertEqual(
            [item.args for item in killpg.call_args_list],
            [(43000, signal.SIGTERM), (43000, signal.SIGKILL)],
        )
        self.assertEqual([item.kwargs for item in child.wait.call_args_list], [{"timeout": 30}, {"timeout": 15}])
        child.terminate.assert_not_called()
        child.kill.assert_not_called()

    def test_pressure_and_outer_term_stop_foreground_and_verify_daemon_cleanup(self):
        for cancel in ("pressure", "outer-term", "unverified-daemon"):
            with self.subTest(cancel=cancel):
                self.exercise_compressed_cancellation(cancel)

    def exercise_compressed_cancellation(self, cancel):
        signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
        old_handlers = {signum: signal.getsignal(signum) for signum in signals}
        loop = "/dev/loop17"
        container_id = "a" * 64
        events = []
        run_id = ""
        child = None
        mounted = False
        containers_remain = True
        real_popen = subprocess.Popen
        stage = self.root / cancel
        stage.mkdir(mode=0o700)
        real_home = self.root
        self.namespace["ROOT"] = stage
        ready = stage / "foreground-ready"
        cli_stopped = stage / "cli-stopped"
        shell_cleaned = stage / "shell-cleaned"
        cli = stage / "fake_docker.py"
        cli.write_text(
            "import os, signal\n"
            "from pathlib import Path\n"
            "def terminate(signum, frame):\n"
            "    Path(os.environ['CLI_STOPPED']).touch()\n"
            "    raise SystemExit(0)\n"
            "signal.signal(signal.SIGTERM, terminate)\n"
            "Path(os.environ['CLI_READY']).touch()\n"
            "while True: signal.pause()\n"
        )

        def fake_run(command, *args, check=True, timeout=30):
            nonlocal mounted, containers_remain
            operation = (Path(command).name, *args)
            events.append(operation)
            if operation[0] == "losetup" and args[0] == "--find":
                return loop
            if operation[0] == "mount":
                mounted = True
            if operation[0] == "findmnt":
                return loop if mounted else ""
            if operation[0] == "umount":
                (Path(args[0]) / "restore-drills").rmdir()
                mounted = False
            if operation[0:3] == ("docker", "container", "ls"):
                self.assertIn(f"label=org.jobseek.postgresql.restore-run={run_id}", args)
                if containers_remain:
                    return f"{container_id} jobseek-postgresql-restore-load-{run_id}"
            if operation[0:3] == ("docker", "container", "rm"):
                self.assertEqual(args[-1], container_id)
                self.assertTrue(cli_stopped.exists())
                self.assertTrue(shell_cleaned.exists())
                if cancel != "unverified-daemon":
                    containers_remain = False
            return ""

        def launch(_arguments, *, start_new_session, pass_fds, env):
            nonlocal child, run_id
            run_id = env["JOBSEEK_POSTGRES_RESTORE_RUN_ID"]
            child = real_popen(
                [
                    "bash", "-c", "trap 'touch \"$SHELL_CLEANED\"; exit 124' TERM; \"$1\" \"$2\"; exit 1",
                    "_", sys.executable, str(cli),
                ],
                env={
                    **env, "CLI_READY": str(ready), "CLI_STOPPED": str(cli_stopped),
                    "SHELL_CLEANED": str(shell_cleaned),
                },
                start_new_session=start_new_session,
            )
            until = time.monotonic() + 5
            while not ready.exists() and time.monotonic() < until:
                time.sleep(0.01)
            self.assertTrue(ready.exists())
            if cancel == "outer-term":
                # Cancel during Popen assignment. The wrapper keeps ownership
                # until Popen returns and then forwards TERM to the exact group.
                os.kill(os.getpid(), signal.SIGTERM)
            else:
                self.namespace["root_free"] = lambda: 11 * 2**30
            return child

        self.namespace["run"] = fake_run
        failure = "remain" if cancel == "unverified-daemon" else (
            "interrupted" if cancel == "outer-term" else "physical root reserve"
        )
        expected_error = InterruptedError if cancel == "outer-term" else RuntimeError
        try:
            with (
                patch("os.geteuid", return_value=0),
                patch("os.cpu_count", return_value=4),
                patch("os.umask"),
                patch("subprocess.Popen", side_effect=launch),
                self.assertRaisesRegex(expected_error, failure),
            ):
                self.namespace["restore_compressed"](["/reviewed/drill", "exact-label"])
            self.assertTrue(cli_stopped.exists())
            self.assertTrue(shell_cleaned.exists())
            daemon_cleanup = next(i for i, entry in enumerate(events) if entry[:3] == ("docker", "container", "rm"))
            if cancel == "unverified-daemon":
                self.assertTrue(list(stage.glob("*/scratch.btrfs")))
                self.assertFalse(any(entry[0] == "umount" for entry in events))
            else:
                unmount = next(i for i, entry in enumerate(events) if entry[0] == "umount")
                self.assertLess(daemon_cleanup, unmount)
                self.assertFalse(list(stage.glob("*/scratch.btrfs")))
        finally:
            if child is not None and child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait(timeout=5)
            for signum, handler in old_handlers.items():
                signal.signal(signum, handler)
            self.namespace["ROOT"] = real_home
            self.namespace["root_free"] = lambda: 60 * 2**30

    def test_cleanup_rejects_an_unexpected_container_even_with_the_label(self):
        command = Mock(return_value=f"{'a' * 64} postgres")
        self.namespace["run"] = command
        with self.assertRaisesRegex(RuntimeError, "Cannot attest"):
            self.namespace["remove_owned_containers"]("20261118T010000Z729")
        self.assertEqual(command.call_count, 1)
        self.assertEqual(command.call_args.args[:3], ("/usr/bin/docker", "container", "ls"))

    def test_physical_pressure_interrupts_even_when_virtual_space_is_large(self):
        self.namespace["root_free"] = lambda: 11 * 2**30
        child = Mock()
        child.poll.return_value = None
        with self.assertRaisesRegex(RuntimeError, "physical root reserve"):
            self.namespace["wait_for_restore"](child)
        child.poll.return_value = 0
        child.returncode = 0
        with self.assertRaisesRegex(RuntimeError, "physical root reserve"):
            self.namespace["wait_for_restore"](child)

    def test_prolonged_memory_pressure_interrupts_restore(self):
        self.namespace["memory_free"] = lambda: 800 * 2**20
        child = Mock()
        child.poll.return_value = None
        with patch("time.monotonic", side_effect=[0, 1, 6, 11]), patch("time.sleep"):
            with self.assertRaisesRegex(RuntimeError, "host memory reserve"):
                self.namespace["wait_for_restore"](child)

if __name__ == "__main__":
    unittest.main()
