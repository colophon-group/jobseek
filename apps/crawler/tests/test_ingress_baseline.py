"""Tests for the repo-owned Hetzner ingress and SSH baseline."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
FIREWALL_SCRIPT = ROOT / "scripts" / "manage-hetzner-ingress.py"
CONFORMANCE_SCRIPT = ROOT / "scripts" / "jobseek-ingress-conformance.py"
INGRESS_WORKFLOW = ROOT / ".github/workflows/deploy-hetzner-ingress.yml"
INGRESS_TRANSPORT = ROOT / "deploy/networking/run-remote.sh"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


firewall = _load("manage_hetzner_ingress", FIREWALL_SCRIPT)
conformance = _load("jobseek_ingress_conformance", CONFORMANCE_SCRIPT)


def _workflow_job(workflow: str, name: str) -> str:
    start = workflow.index(f"  {name}:\n")
    following = re.search(r"^  [a-z0-9-]+:\n", workflow[start + 1 :], flags=re.MULTILINE)
    end = start + 1 + following.start() if following is not None else len(workflow)
    return workflow[start:end]


def test_provider_rules_are_default_deny_with_only_ssh_and_icmp() -> None:
    rules = firewall._desired_rules()

    assert [(rule["protocol"], rule.get("port")) for rule in rules] == [
        ("tcp", "22"),
        ("icmp", None),
    ]
    assert all(rule["direction"] == "in" for rule in rules)
    assert all(rule["source_ips"] == ["0.0.0.0/0", "::/0"] for rule in rules)


def test_provider_api_paths_redact_resource_ids() -> None:
    assert (
        firewall._redacted_api_path("/firewalls/123/actions/set_rules")
        == "/firewalls/{id}/actions/set_rules"
    )
    assert firewall._redacted_api_path("/actions/456") == "/actions/{id}"


def test_rule_comparison_is_order_insensitive_but_exact() -> None:
    desired = firewall._desired_rules()

    assert firewall._rules_match(list(reversed(desired)), desired)
    widened = [dict(rule) for rule in desired]
    widened[0] = {**widened[0], "port": "22-23"}
    assert not firewall._rules_match(widened, desired)


class InventoryClient:
    def __init__(self, servers) -> None:
        self.servers = servers

    def request(self, method: str, path: str):
        assert method == "GET"
        assert path == "/servers?per_page=50"
        return {"servers": self.servers}


def _server(server_id: int, name: str, address: str, private: str) -> dict:
    return {
        "id": server_id,
        "name": name,
        "labels": {
            "role": {1: "crawler-browser", 2: "postgresql", 3: "typesense", 4: "murmur"}[server_id]
        },
        "public_net": {"ipv4": {"ip": address}},
        "private_net": [{"ip": private}],
    }


def test_target_discovery_is_exact_and_excludes_murmur() -> None:
    servers = [
        _server(1, "nbg1-node-01", "192.0.2.1", "10.0.0.2"),
        _server(2, "nbg1-node-02", "192.0.2.2", "10.0.0.3"),
        _server(3, "nbg1-node-03", "192.0.2.3", "10.0.0.4"),
        _server(4, "nbg1-node-04", "192.0.2.4", "10.0.0.5"),
    ]

    targets = firewall.discover_targets(
        InventoryClient(servers),
        {
            "crawler": "192.0.2.1",
            "postgresql": "192.0.2.2",
            "typesense": "192.0.2.3",
        },
    )

    assert {role: item["id"] for role, item in targets.items()} == {
        "crawler": 1,
        "postgresql": 2,
        "typesense": 3,
    }

    with pytest.raises(firewall.IngressError, match="unexpected crawler server role label"):
        firewall.discover_targets(
            InventoryClient(servers),
            {
                "crawler": "192.0.2.4",
                "postgresql": "192.0.2.2",
                "typesense": "192.0.2.3",
            },
        )


def test_firewall_summary_requires_exact_target_coverage() -> None:
    targets = {
        "crawler": {"id": 1},
        "postgresql": {"id": 2},
        "typesense": {"id": 3},
    }
    managed = {
        "rules": firewall._desired_rules(),
        "applied_to": [
            {"type": "server", "server": {"id": 1}},
            {"type": "server", "server": {"id": 2}},
            {"type": "server", "server": {"id": 3}},
        ],
    }

    assert firewall._summary(managed, targets, 0)["target_coverage_exact"] is True
    managed["applied_to"].append({"type": "server", "server": {"id": 4}})
    assert firewall._summary(managed, targets, 0)["target_coverage_exact"] is False


class StatefulFirewallClient:
    def __init__(self) -> None:
        self.firewall = None

    def wait_action(self, _action) -> None:
        pass

    def request(self, method: str, path: str, *, body=None, allow_not_found=False):
        del allow_not_found
        if method == "GET" and path == "/firewalls?per_page=50":
            return {"firewalls": [self.firewall] if self.firewall else []}
        if method == "POST" and path == "/firewalls":
            self.firewall = {
                "id": 99,
                "name": body["name"],
                "labels": body["labels"],
                "rules": body["rules"],
                "applied_to": [],
            }
            return {"firewall": self.firewall, "actions": []}
        if method == "GET" and path == "/firewalls/99":
            return {"firewall": self.firewall}
        if method == "POST" and path.endswith("/actions/set_rules"):
            self.firewall["rules"] = body["rules"]
            return {"action": None}
        if method == "POST" and path.endswith("/actions/apply_to_resources"):
            self.firewall["applied_to"].extend(body["apply_to"])
            return {"action": None}
        if method == "POST" and path.endswith("/actions/remove_from_resources"):
            removed = {item["server"]["id"] for item in body["remove_from"]}
            self.firewall["applied_to"] = [
                item for item in self.firewall["applied_to"] if item["server"]["id"] not in removed
            ]
            return {"action": None}
        if method == "DELETE" and path == "/firewalls/99":
            self.firewall = None
            return {"action": None}
        raise AssertionError((method, path, body))


def test_new_provider_firewall_can_be_rolled_back_without_ids_in_output(tmp_path: Path) -> None:
    client = StatefulFirewallClient()
    state_path = tmp_path / "rollback.json"
    targets = {
        "crawler": {"id": 1},
        "postgresql": {"id": 2},
        "typesense": {"id": 3},
    }

    summary = firewall.apply(client, targets, state_path)

    assert summary == {
        "managed_firewall_present": True,
        "desired_rules_exact": True,
        "target_coverage_exact": True,
        "target_count": 3,
        "unrelated_firewall_count": 0,
    }
    assert state_path.stat().st_mode & 0o777 == 0o600
    assert "99" not in str(summary)

    firewall.rollback(client, state_path)
    assert client.firewall is None


def test_partial_provider_apply_rolls_back_automatically(tmp_path: Path, monkeypatch) -> None:
    client = StatefulFirewallClient()
    original = firewall._apply_server
    calls = 0

    def fail_second_apply(client_arg, firewall_id, server_id):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise firewall.IngressError("injected apply failure")
        original(client_arg, firewall_id, server_id)

    monkeypatch.setattr(firewall, "_apply_server", fail_second_apply)
    targets = {
        "crawler": {"id": 1},
        "postgresql": {"id": 2},
        "typesense": {"id": 3},
    }

    with pytest.raises(firewall.IngressError, match="injected apply failure"):
        firewall.apply(client, targets, tmp_path / "rollback.json")

    assert client.firewall is None


def test_external_verifier_rejects_any_sensitive_open_port(monkeypatch) -> None:
    targets = {
        "crawler": _server(1, "crawler", "192.0.2.1", "10.0.0.2"),
        "postgresql": _server(2, "postgresql", "192.0.2.2", "10.0.0.3"),
        "typesense": _server(3, "typesense", "192.0.2.3", "10.0.0.4"),
    }
    monkeypatch.setattr(firewall, "_probe_port", lambda _address, port: port == 22)
    assert firewall.verify_external(targets)["compliant"] is True

    monkeypatch.setattr(firewall, "_probe_port", lambda _address, port: port in {22, 5432})
    with pytest.raises(firewall.IngressError, match="external ingress"):
        firewall.verify_external(targets)


def test_listener_scope_parser_distinguishes_public_wildcard_private_and_loopback() -> None:
    parsed = conformance._listener_scopes(
        "LISTEN 0 128 0.0.0.0:9093 0.0.0.0:*\n"
        "LISTEN 0 128 127.0.0.1:9094 0.0.0.0:*\n"
        "LISTEN 0 128 10.0.0.3:5432 0.0.0.0:*\n"
        "LISTEN 0 128 8.8.8.8:8108 0.0.0.0:*\n"
    )

    assert parsed == {
        9093: {"wildcard"},
        9094: {"loopback"},
        5432: {"private"},
        8108: {"public"},
    }


def test_crawler_audit_reports_only_fixed_metrics_scope_categories(monkeypatch) -> None:
    listeners = (
        "LISTEN 0 128 127.0.0.1:9093 0.0.0.0:*\n"
        "LISTEN 0 128 0.0.0.0:9094 0.0.0.0:*\n"
        "LISTEN 0 128 10.0.0.8:9095 0.0.0.0:*\n"
        "LISTEN 0 128 8.8.8.8:9097 0.0.0.0:*\n"
        "LISTEN 0 128 127.0.0.1:9098 0.0.0.0:*\n"
        "LISTEN 0 128 0.0.0.0:9098 0.0.0.0:*\n"
    )

    def run(command):
        return conformance.CommandResult(0, listeners if command == ["ss", "-H", "-lnt"] else "")

    monkeypatch.setattr(conformance, "_run", run)
    monkeypatch.setattr(conformance, "_ufw_state", lambda *_args, **_kwargs: {"compliant": True})
    monkeypatch.setattr(conformance, "_sshd_state", lambda _output: {"compliant": True})
    state = conformance.audit("crawler", "10.0.0.2")

    assert state["required_listener_scope"] is False
    assert state["compliant"] is False
    assert state["metrics_listener_diagnostics"] == {
        "9093": "loopback_only",
        "9094": "includes_non_loopback",
        "9095": "includes_non_loopback",
        "9096": "missing",
        "9097": "includes_non_loopback",
        "9098": "includes_non_loopback",
    }
    assert "10.0.0." not in json.dumps(state)
    assert "8.8.8.8" not in json.dumps(state)


def test_sshd_parser_requires_key_only_root_and_an_explicit_user_allowlist() -> None:
    state = conformance._sshd_state(
        "authenticationmethods publickey\n"
        "passwordauthentication no\n"
        "kbdinteractiveauthentication no\n"
        "pubkeyauthentication yes\n"
        "permitrootlogin without-password\n"
        "disableforwarding yes\n"
        "gatewayports no\n"
        "permittunnel no\n"
        "permituserenvironment no\n"
        "x11forwarding no\n"
        "allowusers root\n"
        "allowusers deploy\n"
    )
    assert state["compliant"] is True

    unexpected_user = conformance._sshd_state(
        "authenticationmethods publickey\n"
        "passwordauthentication no\n"
        "kbdinteractiveauthentication no\n"
        "pubkeyauthentication yes\n"
        "permitrootlogin prohibit-password\n"
        "disableforwarding yes\n"
        "gatewayports no\n"
        "permittunnel no\n"
        "permituserenvironment no\n"
        "x11forwarding no\n"
        "allowusers root\n"
        "allowusers deploy operator\n"
    )
    assert unexpected_user["explicit_user_allowlist"] is False
    assert unexpected_user["compliant"] is False

    conflicting_setting = conformance._sshd_state(
        "authenticationmethods publickey\n"
        "passwordauthentication no\n"
        "passwordauthentication yes\n"
        "kbdinteractiveauthentication no\n"
        "pubkeyauthentication yes\n"
        "permitrootlogin prohibit-password\n"
        "disableforwarding yes\n"
        "gatewayports no\n"
        "permittunnel no\n"
        "permituserenvironment no\n"
        "x11forwarding no\n"
        "allowusers root\n"
    )
    assert conflicting_setting["key_only"] is False
    assert conflicting_setting["compliant"] is False

    assert (
        conformance._sshd_state("passwordauthentication yes\nallowusers root\n")["compliant"]
        is False
    )


def test_host_only_audit_reuses_exact_host_policy_without_reading_postgres(
    monkeypatch,
) -> None:
    sshd = (
        "authenticationmethods publickey\n"
        "passwordauthentication no\n"
        "kbdinteractiveauthentication no\n"
        "pubkeyauthentication yes\n"
        "permitrootlogin prohibit-password\n"
        "disableforwarding yes\n"
        "gatewayports no\n"
        "permittunnel no\n"
        "permituserenvironment no\n"
        "x11forwarding no\n"
        "allowusers root\n"
        "allowusers deploy\n"
    )

    def run(command):
        if command == ["ufw", "status", "verbose"]:
            return conformance.CommandResult(
                0,
                "Status: active\nDefault: deny (incoming), allow (outgoing), disabled (routed)\n",
            )
        if command == ["ufw", "show", "added"]:
            return conformance.CommandResult(
                0,
                "ufw allow 22/tcp\nufw allow from 10.0.0.2 to any port 5432 proto tcp\n",
            )
        if command == ["sshd", "-T"]:
            return conformance.CommandResult(0, sshd)
        if command == ["passwd", "-S", "root"]:
            return conformance.CommandResult(0, "root L 2026-07-22 0 99999 7 -1\n")
        raise AssertionError(f"host-only audit ran unexpected command: {command}")

    monkeypatch.setattr(conformance, "_run", run)

    state = conformance.audit("postgresql", "10.0.0.2", host_only=True)

    assert state["scope"] == "host"
    assert state["required_listener_scope"] is None
    assert state["root_password_locked"] is True
    assert "postgresql" not in state
    assert state["compliant"] is True


def test_ufw_parser_requires_only_the_role_private_service_path() -> None:
    status = "Status: active\nDefault: deny (incoming), allow (outgoing), disabled (routed)\n"
    added = "ufw allow 22/tcp\nufw allow from 10.0.0.2 to any port 5432 proto tcp\n"

    assert conformance._ufw_state(
        status, added, "postgresql", conformance._private_address("10.0.0.2")
    )["compliant"]
    assert not conformance._ufw_state(
        status, "ufw allow 22/tcp\n", "postgresql", conformance._private_address("10.0.0.2")
    )["compliant"]


@pytest.fixture
def postgresql_hba() -> list[dict]:
    # The complete ordered policy written by harden-postgresql.sh, with full arrays.
    policy = [
        ("local", None, None, ["all"], ["justup_feed_readonly"], "reject"),
        ("local", None, None, ["all"], ["all"], "trust"),
        ("host", "127.0.0.1", "255.255.255.255", ["crawler"], ["crawler"], "scram-sha-256"),
        (
            "host",
            "127.0.0.1",
            "255.255.255.255",
            ["crawler"],
            ["jobseek_labeller_readonly"],
            "scram-sha-256",
        ),
        (
            "host",
            "::1",
            "ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff",
            ["crawler"],
            ["crawler"],
            "scram-sha-256",
        ),
        (
            "host",
            "::1",
            "ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff",
            ["crawler"],
            ["jobseek_labeller_readonly"],
            "scram-sha-256",
        ),
        ("host", "10.0.0.3", "255.255.255.255", ["crawler"], ["crawler"], "scram-sha-256"),
        (
            "host",
            "10.0.0.3",
            "255.255.255.255",
            ["crawler"],
            ["jobseek_labeller_readonly"],
            "scram-sha-256",
        ),
        (
            "host",
            "10.0.0.3",
            "255.255.255.255",
            ["crawler"],
            ["justup_feed_readonly"],
            "scram-sha-256",
        ),
    ]
    return [
        dict(
            zip(
                (
                    "rule_number",
                    "type",
                    "address",
                    "netmask",
                    "database",
                    "user_name",
                    "auth_method",
                    "options",
                    "error",
                ),
                (number, *rule, None, None),
                strict=True,
            )
        )
        for number, rule in enumerate(policy, 1)
    ]


@pytest.fixture
def postgresql_hba_source() -> bytes:
    hardener = (ROOT / "deploy/networking/harden-postgresql.sh").read_text(encoding="utf-8")
    write_hba = hardener.split("\nwrite_hba() {\n", 1)[1]
    source = write_hba.split('cat >"$temporary" <<EOF\n', 1)[1].split("\nEOF\n", 1)[0] + "\n"
    return source.replace("${CRAWLER_PRIVATE_IP}", "10.0.0.3").encode("utf-8")


@pytest.fixture
def postgresql_state(monkeypatch, postgresql_hba, postgresql_hba_source):
    class NetworkConfig:
        @staticmethod
        def read_text(*, encoding: str) -> str:
            assert encoding == "utf-8"
            return "JOBSEEK_POSTGRES_LISTEN_ADDRESSES=127.0.0.1,10.0.0.4\n"

        @staticmethod
        def stat():
            return SimpleNamespace(st_uid=0, st_gid=0, st_mode=0o100600)

    monkeypatch.setattr(conformance, "POSTGRES_NETWORK_CONFIG", NetworkConfig())

    def state(
        *,
        hba_stdout=None,
        hba_returncode=0,
        hba_source=None,
        proof_override=None,
        shm_bytes=1073741824,
        bounded_log=True,
        socket_outcome="reject_observed",
    ):
        def run(command):
            if command[:4] == [
                "docker",
                "inspect",
                "--format",
                "{{json .HostConfig.LogConfig}}",
            ]:
                config = {"max-size": "50m", "max-file": "3"} if bounded_log else {}
                return conformance.CommandResult(
                    0, json.dumps({"Type": "json-file", "Config": config})
                )
            if command[:2] == ["docker", "inspect"]:
                return conformance.CommandResult(0, str(shm_bytes))
            if command[-2:] == ["-B1", "/dev/shm"]:
                return conformance.CommandResult(
                    0,
                    "Filesystem 1B-blocks Used Available Use% Mounted on\n"
                    f"shm {shm_bytes} 67108864 1006632960 7% /dev/shm\n",
                )
            if "pg_settings" in command[-1]:
                return conformance.CommandResult(
                    0,
                    "listen_addresses|127.0.0.1,10.0.0.4\n"
                    "password_encryption|scram-sha-256\nssl|off\n",
                )
            if "pg_conf_load_time()" in command[-1]:
                assert "pg_read_file('/var/lib/postgresql/data/pg_hba.conf',0,4096)" in command[-1]
                return conformance.CommandResult(
                    0,
                    json.dumps(
                        {
                            "source_within_4096_bytes": True,
                            "first_active_source_line_reject": True,
                            "file_mtime_at_or_before_config_load": True,
                        }
                    ),
                )
            assert command[:10] == [
                "docker",
                "exec",
                "container",
                "psql",
                "-U",
                "crawler",
                "-d",
                "crawler",
                "-At",
                "-c",
            ]
            # Include expansion can reuse file-local line numbers. The query must
            # preserve full arrays, errors and options in PostgreSQL's effective order.
            # Source proof must inspect only the fixed canonical path, with a bound.
            assert command[-1] == (
                "select json_build_object('source_path_exact',current_setting('hba_file')="
                "'/var/lib/postgresql/data/pg_hba.conf','source_sha256',encode(sha256("
                "pg_read_binary_file('/var/lib/postgresql/data/pg_hba.conf',0,4096)),'hex'),"
                "'rules',coalesce(json_agg(row_to_json(rules) order by rule_number nulls last),"
                "'[]'::json)) from (select rule_number,type,address,netmask,database,user_name,"
                "auth_method,options,error from pg_hba_file_rules) rules"
            )
            source = postgresql_hba_source if hba_source is None else hba_source
            proof = {
                "source_path_exact": True,
                "source_sha256": hashlib.sha256(source[:4096]).hexdigest(),
                "rules": postgresql_hba,
                **(proof_override or {}),
            }
            return conformance.CommandResult(
                hba_returncode,
                json.dumps(proof) if hba_stdout is None else hba_stdout,
            )

        monkeypatch.setattr(conformance, "_run", run)
        monkeypatch.setattr(
            conformance, "_feed_local_socket_outcome", lambda _container: socket_outcome
        )
        return conformance._postgres_state("container", conformance._private_address("10.0.0.3"))

    return state


def test_postgresql_conformance_accepts_only_complete_ordered_policy(postgresql_state) -> None:
    state = postgresql_state()
    assert state["hba_exact"] is True
    assert state["compliant"] is True
    assert state["feed_hba_diagnostics"] == {
        "source_exact": True,
        "parsed_first_local_reject": True,
        "parsed_second_local_trust": True,
        "parsed_feed_local_rule_count": "one",
        "parsed_feed_host_rule_count": "one",
        "parsed_feed_host_rule_at_nine": True,
        "parsed_errors_absent": True,
        "source_within_4096_bytes": True,
        "first_active_source_line_reject": True,
        "file_mtime_at_or_before_config_load": True,
        "effective_local_socket": "reject_observed",
        "effective_feed_host_rule": "unproved",
    }
    assert "10.0.0." not in json.dumps(state)


def test_full_hba_mismatch_does_not_claim_feed_rule_is_missing(
    postgresql_state, postgresql_hba_source
) -> None:
    state = postgresql_state(hba_source=postgresql_hba_source + b"# unrelated edit\n")
    assert state["hba_exact"] is False
    assert state["compliant"] is False
    assert state["feed_hba_diagnostics"]["source_exact"] is False
    assert state["feed_hba_diagnostics"]["parsed_feed_host_rule_at_nine"] is True
    assert state["feed_hba_diagnostics"]["parsed_feed_host_rule_count"] == "one"
    assert state["feed_hba_diagnostics"]["effective_feed_host_rule"] == "unproved"


def test_socket_diagnostic_does_not_change_existing_hba_conformance(postgresql_state) -> None:
    state = postgresql_state(socket_outcome="accepted_unsafe")
    assert state["hba_exact"] is True
    assert state["compliant"] is True
    assert state["feed_hba_diagnostics"]["effective_local_socket"] == "accepted_unsafe"


def test_feed_file_diagnostics_fail_closed_without_raw_output(monkeypatch) -> None:
    monkeypatch.setattr(
        conformance, "_run", lambda _command: conformance.CommandResult(1, "raw HBA or error")
    )
    assert set(conformance._feed_hba_file_diagnostics("postgres").values()) == {None}

    def fail(_command):
        raise conformance.ConformanceError("raw error")

    monkeypatch.setattr(conformance, "_run", fail)
    assert set(conformance._feed_hba_file_diagnostics("postgres").values()) == {None}


def test_feed_socket_probe_reports_only_categorical_outcomes(monkeypatch) -> None:
    def reject(command, **kwargs):
        assert command[:7] == [
            "docker",
            "exec",
            "-e",
            "PGPASSWORD=",
            "-e",
            "PGPASSFILE=/dev/null",
            "postgres",
        ]
        assert kwargs["timeout"] == 8
        return SimpleNamespace(
            returncode=1,
            stdout=b"",
            stderr=b"pg_hba.conf rejects connection for private address 10.0.0.3",
        )

    monkeypatch.setattr(conformance.subprocess, "run", reject)
    assert conformance._feed_local_socket_outcome("postgres") == "reject_observed"
    monkeypatch.setattr(
        conformance.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout=b"1\n", stderr=b""),
    )
    assert conformance._feed_local_socket_outcome("postgres") == "accepted_unsafe"
    monkeypatch.setattr(
        conformance.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=1, stdout=b"", stderr=b"role does not exist: private row"
        ),
    )
    assert conformance._feed_local_socket_outcome("postgres") == "unproved"


def test_postgresql_hba_source_contract_matches_hardener_below_read_bound(postgresql_hba_source):
    assert (
        conformance.POSTGRES_HBA_SOURCE.format(crawler_ip="10.0.0.3").encode("utf-8")
        == postgresql_hba_source
    )
    assert len(conformance.POSTGRES_HBA_SOURCE.format(crawler_ip="192.168.255.255").encode()) < 4096


@pytest.mark.parametrize(
    "first_rule",
    [
        b'local "all" justup_feed_readonly reject',
        b'local all "justup_feed_readonly" reject',
        b"include 'reader-local.conf'",
    ],
)
def test_postgresql_conformance_rejects_changed_source_despite_identical_parsed_rules(
    postgresql_state, postgresql_hba_source, first_rule
) -> None:
    assert postgresql_state()["hba_exact"] is True
    changed = postgresql_hba_source.replace(b"local all justup_feed_readonly reject", first_rule, 1)
    # pg_hba_file_rules drops token quoting and expands includes. Keep its entire
    # projection identical here so only the raw-source proof can refuse the change.
    state = postgresql_state(hba_source=changed)
    assert state["hba_exact"] is False
    assert state["compliant"] is False


@pytest.mark.parametrize("suffix", [b"\n", b"\ninclude 'extra.conf'\n", b"x" * 8192])
def test_postgresql_conformance_rejects_appended_hba_source(
    postgresql_state, postgresql_hba_source, suffix
) -> None:
    assert not postgresql_state(hba_source=postgresql_hba_source + suffix)["hba_exact"]


@pytest.mark.parametrize(
    "proof",
    [
        {"source_path_exact": False},
        {"source_path_exact": None},
        {"source_path_exact": 1},
        {"source_sha256": None},
        {"source_sha256": ""},
        {"source_sha256": "0" * 64},
    ],
)
def test_postgresql_conformance_rejects_unavailable_or_mismatched_source_proof(
    postgresql_state, proof
) -> None:
    state = postgresql_state(proof_override=proof)
    assert state["hba_exact"] is False
    assert state["compliant"] is False


def test_postgresql_conformance_rejects_missing_source_proof(postgresql_state, postgresql_hba):
    # A successful legacy view-only query is no longer sufficient evidence.
    assert not postgresql_state(hba_stdout=json.dumps(postgresql_hba))["hba_exact"]


@pytest.mark.parametrize("row", [0, 1, 2, 3, 4, 5, 6, 7, 8])
@pytest.mark.parametrize("field", ["database", "user_name"])
def test_postgresql_conformance_rejects_extra_array_members(
    postgresql_state, postgresql_hba, row, field
) -> None:
    postgresql_hba[row][field].append("additional_identity")
    state = postgresql_state()
    assert state["hba_exact"] is False
    assert state["compliant"] is False


@pytest.mark.parametrize("row", [0, 1, 2, 8])
def test_postgresql_conformance_rejects_authentication_options(
    postgresql_state, postgresql_hba, row
) -> None:
    postgresql_hba[row]["options"] = ["map=unexpected"]
    assert not postgresql_state()["hba_exact"]


@pytest.mark.parametrize("location", ["extra_row", "existing_row"])
def test_postgresql_conformance_rejects_every_invalid_hba_row(
    postgresql_state, postgresql_hba, location
) -> None:
    invalid = {key: None for key in postgresql_hba[0]}
    invalid["error"] = "invalid authentication rule"
    if location == "extra_row":
        postgresql_hba.append(invalid)
    else:
        postgresql_hba[2] = invalid
    state = postgresql_state()
    assert state["hba_exact"] is False
    assert state["compliant"] is False


@pytest.mark.parametrize("first,second", [(0, 1), (1, 2), (2, 3), (6, 8)])
def test_postgresql_conformance_rejects_reordered_policy(
    postgresql_state, postgresql_hba, first, second
) -> None:
    postgresql_hba[first], postgresql_hba[second] = postgresql_hba[second], postgresql_hba[first]
    # PostgreSQL assigns rule numbers after include expansion and parsing; a real
    # reordered file has consecutive rule numbers but different authentication order.
    for number, rule in enumerate(postgresql_hba, 1):
        rule["rule_number"] = number
    assert not postgresql_state()["hba_exact"]


@pytest.mark.parametrize("row", [0, 8])
def test_postgresql_conformance_rejects_missing_feed_rules(
    postgresql_state, postgresql_hba, row
) -> None:
    postgresql_hba.pop(row)
    state = postgresql_state()
    assert not state["hba_exact"]
    if row == 0:
        assert state["feed_hba_diagnostics"]["parsed_feed_local_rule_count"] == "none"
    else:
        assert state["feed_hba_diagnostics"]["parsed_feed_host_rule_count"] == "none"
        assert state["feed_hba_diagnostics"]["parsed_feed_host_rule_at_nine"] is False


def test_postgresql_conformance_rejects_extra_feed_loopback(
    postgresql_state, postgresql_hba
) -> None:
    postgresql_hba.append({**postgresql_hba[8], "rule_number": 10, "address": "127.0.0.1"})
    state = postgresql_state()
    assert not state["hba_exact"]
    assert state["feed_hba_diagnostics"]["parsed_feed_host_rule_count"] == "multiple"


@pytest.mark.parametrize("duplicate", ["extra", "replacement"])
def test_postgresql_conformance_rejects_duplicate_rules(
    postgresql_state, postgresql_hba, duplicate
) -> None:
    if duplicate == "extra":
        postgresql_hba.append({**postgresql_hba[2], "rule_number": 10})
    else:
        postgresql_hba[3] = {**postgresql_hba[2], "rule_number": 4}
    assert not postgresql_state()["hba_exact"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("address", "10.0.0.2"),
        ("netmask", "255.255.255.0"),
        ("type", "hostssl"),
        ("auth_method", "trust"),
        ("error", ""),
        ("options", []),
        ("rule_number", None),
        ("rule_number", True),
        ("rule_number", 1.0),
        ("database", "crawler"),
        ("user_name", None),
    ],
)
def test_postgresql_conformance_rejects_changed_or_malformed_rule_fields(
    postgresql_state, postgresql_hba, field, value
) -> None:
    postgresql_hba[0 if field == "rule_number" else 8][field] = value
    assert not postgresql_state()["hba_exact"]


@pytest.mark.parametrize("output", ["", "not-json", "null", "{}", "[]", "[null]", "[{}]"])
def test_postgresql_conformance_fails_closed_on_malformed_hba_output(
    postgresql_state, output
) -> None:
    state = postgresql_state(hba_stdout=output)
    assert state["hba_exact"] is False
    assert state["compliant"] is False


def test_postgresql_conformance_rejects_missing_field(postgresql_state, postgresql_hba) -> None:
    del postgresql_hba[0]["error"]
    assert not postgresql_state()["hba_exact"]


def test_postgresql_conformance_fails_closed_on_hba_query_failure(postgresql_state) -> None:
    # Even canonical-looking output cannot override an unsuccessful inspection.
    state = postgresql_state(hba_returncode=1)
    assert state["hba_exact"] is False
    assert state["compliant"] is False


def test_postgresql_conformance_retains_container_resource_checks(postgresql_state) -> None:
    unbounded = postgresql_state(bounded_log=False)
    assert unbounded["bounded_container_log"] is False
    assert unbounded["compliant"] is False
    undersized = postgresql_state(shm_bytes=67108864)
    assert undersized["shared_memory_contract"] is False
    assert undersized["compliant"] is False


def test_network_scripts_preserve_automatic_and_future_deploy_rollback() -> None:
    host = (ROOT / "deploy/networking/install-host.sh").read_text(encoding="utf-8")
    postgres = (ROOT / "deploy/networking/harden-postgresql.sh").read_text(encoding="utf-8")
    migration = (ROOT / "deploy/backups/postgresql/migrate-container.sh").read_text(
        encoding="utf-8"
    )
    workflow = INGRESS_WORKFLOW.read_text(encoding="utf-8")
    transport = INGRESS_TRANSPORT.read_text(encoding="utf-8")

    assert "--on-active=15m" in host
    assert "--on-active=15m" in postgres
    assert '--setenv="JOBSEEK_CRAWLER_PRIVATE_IP=' in host
    assert '--setenv="JOBSEEK_POSTGRES_PRIVATE_IP=' in postgres
    assert "root-password-was-unlocked" in host
    assert "postgres-rollback-pre-ingress" in postgres
    assert "host crawler justup_feed_readonly ${CRAWLER_PRIVATE_IP}/32 scram-sha-256" in postgres
    assert postgres.index("local all justup_feed_readonly reject") < postgres.index(
        "local all all trust"
    )
    assert 'run_replacement "$data"' in postgres
    assert "a fresh successful PostgreSQL backup is required" in postgres
    assert "postgresql-network.env" in migration
    assert '--shm-size "$POSTGRES_SHM_SIZE"' in postgres
    assert '--shm-size "$POSTGRES_SHM_SIZE"' in migration
    for script in (postgres, migration):
        assert '--log-driver "$POSTGRES_LOG_DRIVER"' in script
        assert '--log-opt "max-size=$POSTGRES_LOG_MAX_SIZE"' in script
        assert '--log-opt "max-file=$POSTGRES_LOG_MAX_FILES"' in script
    assert postgres.count("POSTGRES_SHM_BYTES") >= 3
    assert migration.count("POSTGRES_SHM_BYTES") >= 3
    assert workflow.index("validate-private-paths:") < workflow.index("commit-hosts:")
    assert "rollback-after-staging-or-validation-failure:" in workflow
    assert workflow.count("Immediately roll back the staged") == 3
    assert workflow.count("Roll back any ") == 3
    assert workflow.count("without writing to production") == 3
    assert "<scripts/jobseek-ingress-conformance.py" in transport
    assert "rollback_pending()" in transport
    assert "provider-audit-conformance:" in workflow
    assert "Require exact provider policy and external port state" in workflow
    assert workflow.index("commit-hosts:") < workflow.index("provider-firewall:")


def test_host_stage_and_postgres_retry_share_exact_conformance_contract() -> None:
    host = (ROOT / "deploy/networking/install-host.sh").read_text(encoding="utf-8")
    workflow = INGRESS_WORKFLOW.read_text(encoding="utf-8")
    transport = INGRESS_TRANSPORT.read_text(encoding="utf-8")

    assert '"$CONFORMANCE" \\\n    --role "$ROLE"' in host
    assert "--host-only" in host
    assert "--require-enforced" in host
    assert "sshd_effective=" not in host
    assert "PostgreSQL data-plane contract is already compliant; skipping replacement" in transport
    assert transport.count('python3 "${payloads[3]}"') == 2
    assert (
        '[[ "$JOBSEEK_HOST_ROLE" == postgresql && -s /var/lib/jobseek-ingress/postgresql/pending ]]'
    ) not in workflow
    postgres_stage = 'bash --noprofile --norc "${payloads[1]}" stage'
    final_stage_conformance = 'python3 "${payloads[3]}" \\\n  --role "$role"'
    assert transport.index(postgres_stage) < transport.index(final_stage_conformance)


def test_network_verification_does_not_sigpipe_live_producers() -> None:
    host = (ROOT / "deploy/networking/install-host.sh").read_text(encoding="utf-8")
    postgres = (ROOT / "deploy/networking/harden-postgresql.sh").read_text(encoding="utf-8")
    workflow = INGRESS_WORKFLOW.read_text(encoding="utf-8")
    transport = INGRESS_TRANSPORT.read_text(encoding="utf-8")

    assert "sshd -T | grep" not in host
    assert "ufw status | grep" not in host
    assert "| grep -Fqx" not in postgres
    assert '"$CONFORMANCE"' in host
    assert "systemctl is-active --quiet ufw.service ||" not in host
    assert host.index("ufw --force disable >/dev/null") < host.index("rm -rf /etc/ufw")
    assert 'settings="$(' in postgres
    assert transport.count("-s /var/lib/jobseek-ingress/pending") >= 2
    assert "-x /usr/local/sbin/jobseek-ingress-baseline" not in workflow + transport


def test_ingress_workflow_pins_every_role_specific_connection() -> None:
    workflow = INGRESS_WORKFLOW.read_text(encoding="utf-8")
    transport = INGRESS_TRANSPORT.read_text(encoding="utf-8")
    combined = workflow + transport

    assert workflow.count("bash deploy/networking/run-remote.sh") == 22
    assert "secrets[" not in workflow
    assert "&& secrets." not in workflow
    assert "appleboy/" not in combined
    assert "accept-new" not in combined
    assert "ssh-keyscan" not in combined
    assert "fingerprint" not in combined.lower()
    assert "/tmp/jobseek-ingress" not in combined
    assert "StrictHostKeyChecking=yes" in transport
    assert "IdentitiesOnly=yes" in transport
    assert 'ssh-keygen -F "$TARGET_HOST"' in transport
    assert "HETZNER_POSTGRES_KNOWN_HOSTS" not in combined
    assert re.search(r"^\s+(?:ssh|scp)\s", workflow, flags=re.MULTILINE) is None

    for host_secret, known_hosts_secret, expected_connections in (
        ("HETZNER_HOST", "HETZNER_CRAWLER_KNOWN_HOSTS", 7),
        ("HETZNER_POSTGRES_HOST", "HETZNER_BACKUP_KNOWN_HOSTS", 9),
        ("HETZNER_TYPESENSE_HOST", "HETZNER_TYPESENSE_KNOWN_HOSTS", 6),
    ):
        assert (
            workflow.count(f"TARGET_HOST: ${{{{ secrets.{host_secret} }}}}") == expected_connections
        )
        assert (
            workflow.count(f"SSH_KNOWN_HOSTS: ${{{{ secrets.{known_hosts_secret} }}}}")
            == expected_connections
        )

    remote_steps = [
        "      - name:" + block
        for block in workflow.split("      - name:")[1:]
        if "bash deploy/networking/run-remote.sh" in block
    ]
    assert len(remote_steps) == 22
    role_mappings = {
        "crawler": ("HETZNER_HOST", "HETZNER_CRAWLER_KNOWN_HOSTS"),
        "postgresql": ("HETZNER_POSTGRES_HOST", "HETZNER_BACKUP_KNOWN_HOSTS"),
        "typesense": ("HETZNER_TYPESENSE_HOST", "HETZNER_TYPESENSE_KNOWN_HOSTS"),
    }
    for step in remote_steps:
        roles = [role for role in role_mappings if f"\n          {role}\n" in step]
        assert len(roles) == 1
        host_secret, known_hosts_secret = role_mappings[roles[0]]
        assert step.count("TARGET_HOST:") == 1
        assert step.count("SSH_KNOWN_HOSTS:") == 1
        assert f"TARGET_HOST: ${{{{ secrets.{host_secret} }}}}" in step
        assert f"SSH_KNOWN_HOSTS: ${{{{ secrets.{known_hosts_secret} }}}}" in step


def test_feed_role_install_uses_merged_main_and_verified_postgresql_transport() -> None:
    workflow = INGRESS_WORKFLOW.read_text(encoding="utf-8")
    transport = INGRESS_TRANSPORT.read_text(encoding="utf-8")
    job = _workflow_job(workflow, "feed-role-maintenance")
    assert 'test "$GITHUB_REF" = refs/heads/main' in job
    assert 'test "$(git rev-parse HEAD)" = "$GITHUB_SHA"' in job
    assert "git ls-remote origin refs/heads/main" in job
    assert job.index("Require the exact current merged main revision") < job.index(
        "Verify applied HBA, transport and install the fixed feed role"
    )
    assert "TARGET_HOST: ${{ secrets.HETZNER_POSTGRES_HOST }}" in job
    assert "SSH_KNOWN_HOSTS: ${{ secrets.HETZNER_BACKUP_KNOWN_HOSTS }}" in job
    assert "install-feed-role|audit-feed-role|" in transport
    assert "justup-feed-readonly-role.py" in transport
    assert "verify-stage" in transport
    assert transport.index("--require-enforced") < transport.index(
        "python3 /usr/local/sbin/jobseek-justup-feed-role install"
    )
    assert "audit-feed-role" in job
    assert "/usr/local/sbin/jobseek-justup-feed-role" in transport


def test_postgresql_rollback_uses_snapshot_when_new_container_is_absent(tmp_path: Path) -> None:
    source = (ROOT / "deploy/networking/harden-postgresql.sh").read_text()
    hba_check = source.split("\nsnapshot_rejects_feed_local_login() {\n", 1)[1].split(
        "\n}\n\nsnapshot_feed_role_boundary()", 1
    )[0]
    rollback = source.split("\nrollback() {\n", 1)[1].split("\n}\n\nrollback_on_error()", 1)[0]
    transaction = tmp_path / "rollback" / "candidate"
    transaction.mkdir(parents=True)
    (transaction / "pg_hba.conf").write_text(
        "local all justup_feed_readonly reject\nlocal all all trust\n"
    )
    (transaction / "feed-role-present").touch()
    pending = tmp_path / "pending"
    pending.write_text(str(transaction) + "\n")
    script = f"""
set -euo pipefail
CURRENT_NAME=postgres
ROLLBACK_NAME=postgres-rollback-pre-ingress
ROLLBACK_ROOT={shlex.quote(str(transaction.parent))}
PENDING_FILE={shlex.quote(str(pending))}
LOG={shlex.quote(str(tmp_path / "calls"))}
fail() {{ exit 90; }}
snapshot_rejects_feed_local_login() {{
{hba_check}
}}
cancel_rollback_timer() {{ :; }}
prepare_cold_mount() {{ [[ "$1" == /existing-pgdata && "$2" == "$ROLLBACK_NAME" ]]; }}
restore_hba() {{ test -s "$1/pg_hba.conf"; }}
wait_ready() {{ :; }}
docker() {{
  printf '%s\\n' "$*" >> "$LOG"
  case "$*" in
    'container inspect postgres-rollback-pre-ingress' | \
    'rm -f postgres' | \
    'rename postgres-rollback-pre-ingress postgres' | \
    'start postgres') return 0 ;;
    'inspect postgres-rollback-pre-ingress --format '*) printf '/existing-pgdata\\n' ;;
    *) return 91 ;;
  esac
}}
rollback() {{
{rollback}
}}
rollback
"""
    result = subprocess.run(["bash", "-s"], input=script, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls").read_text()
    assert "rename postgres-rollback-pre-ingress postgres" in calls
    assert "start postgres" in calls
    assert "exec " not in calls
    assert not pending.exists()

    pending.write_text(str(transaction) + "\n")
    (transaction / "pg_hba.conf").write_text("local all all trust\n")
    rejected = subprocess.run(["bash", "-s"], input=script, capture_output=True, text=True)
    assert rejected.returncode == 90
    assert pending.exists()
    (transaction / "pg_hba.conf").write_text(
        "local all all trust\nlocal all justup_feed_readonly reject\n"
    )
    reversed_order = subprocess.run(["bash", "-s"], input=script, capture_output=True, text=True)
    assert reversed_order.returncode == 90
    assert pending.exists()


@pytest.mark.parametrize(
    "path",
    [
        "deploy/networking/harden-postgresql.sh",
        "deploy/backups/postgresql/migrate-container.sh",
    ],
)
def test_postgresql_cold_mount_preflight_fails_closed(path: str, tmp_path: Path) -> None:
    source = (ROOT / path).read_text()
    first = source.index("\ncold_mount_spec()")
    last = source.index("\n}\n", source.index("\nverify_cold_mount()")) + 3
    functions = source[first:last]
    data = tmp_path / "pgdata"
    (data / "pg_tblspc").mkdir(parents=True)
    cold = tmp_path / "operator" / "cold-tablespaces" / "jobseek_posting_archive"
    cold.parent.mkdir(parents=True)
    script = f"""
set -euo pipefail
COLD_HOST_PATH={shlex.quote(str(cold))}
COLD_CONTAINER_PATH=/var/lib/postgresql/cold/jobseek_posting_archive
DATA={shlex.quote(str(data))}
COLD_BIND=()
fail() {{ printf '%s\\n' "$*" >&2; exit 90; }}
docker() {{
  case "$1" in
    inspect)
      case "$MODE" in
        wrong_bind) printf 'bind|/unexpected|true' ;;
        registered|wrong_inode|bind_missing_path) printf 'bind|%s|true' "$COLD_HOST_PATH" ;;
      esac ;;
    exec)
      if [[ "$*" == *stat* ]]; then
        [[ "$MODE" != wrong_inode ]] && printf '100:234' || printf '100:999'
      fi ;;
    *) return 91 ;;
  esac
}}
stat() {{
  case "$*" in
    "-c %d $DATA")
      [[ "$MODE" != same_device ]] && printf '200\\n' || printf '100\\n' ;;
    "-c %d "*|-c\\ %d:%i\\ *)
      if [[ "$*" == *'%d:%i'* ]]; then printf '100:234\\n'; else printf '100\\n'; fi ;;
    "-c %u:%g:%a $COLD_HOST_PATH")
      [[ "$MODE" != wrong_owner ]] && printf '70:70:700\\n' || printf '0:0:755\\n' ;;
    "-c %u:%g $DATA") printf '70:70\\n' ;;
    "-c %u %a "*)
      [[ "$MODE" != writable_parent ]] && printf '0 755\\n' || printf '0 775\\n' ;;
    "-f -c %a %S %d $COLD_HOST_PATH")
      [[ "$MODE" != low_space ]] && printf '100 4096 50\\n' || printf '0 4096 50\\n' ;;
    *) return 91 ;;
  esac
}}
{functions}
prepare_cold_mount "$DATA" postgres 10000
case "$MODE" in
  absent) [[ -z "${{COLD_BIND[0]:-}}" ]] ;;
  *) [[ "${{COLD_BIND[0]}}" == --mount &&
        "${{COLD_BIND[1]}}" == "type=bind,src=$COLD_HOST_PATH,dst=$COLD_CONTAINER_PATH" ]] ;;
esac
if [[ "$MODE" == registered || "$MODE" == wrong_inode ]]; then verify_cold_mount postgres; fi
"""

    def run(mode: str):
        return subprocess.run(
            ["bash", "-s"],
            input=script,
            capture_output=True,
            text=True,
            env={**os.environ, "MODE": mode},
        )

    assert run("absent").returncode == 0
    unexpected = data / "pg_tblspc" / "16385"
    unexpected.symlink_to("/var/lib/postgresql/unprotected/jobseek_posting_archive")
    unrecognized = run("absent")
    assert unrecognized.returncode == 90
    assert "unrecognized registered PostgreSQL tablespace path" in unrecognized.stderr
    unexpected.unlink()
    assert "missing or symlinked" in run("bind_missing_path").stderr
    cold.mkdir()
    assert run("prepared").returncode == 0
    for mode, message in {
        "wrong_bind": "unexpected PostgreSQL cold mount",
        "same_device": "off the PGDATA device",
        "wrong_owner": "match PGDATA ownership",
        "writable_parent": "root-controlled",
        "low_space": "insufficient free bytes",
    }.items():
        result = run(mode)
        assert result.returncode == 90, (mode, result.stderr)
        assert message in result.stderr

    (data / "pg_tblspc" / "16384").symlink_to("/var/lib/postgresql/cold/jobseek_posting_archive")
    assert "without its registered cold tablespace" in run("prepared").stderr
    assert "files are missing" in run("registered").stderr
    (cold / "PG_16_202307071").mkdir()
    assert run("registered").returncode == 0
    unexpected.symlink_to("/var/lib/postgresql/unprotected/another_tablespace")
    unrecognized = run("registered")
    assert unrecognized.returncode == 90
    assert "unrecognized registered PostgreSQL tablespace path" in unrecognized.stderr
    unexpected.unlink()
    wrong_backing_directory = run("wrong_inode")
    assert wrong_backing_directory.returncode == 90
    assert "different directory" in wrong_backing_directory.stderr


def test_postgresql_mount_only_uses_guarded_replacement_without_changing_network(
    tmp_path: Path,
) -> None:
    source = (ROOT / "deploy/networking/harden-postgresql.sh").read_text()
    functions = source[
        source.index("\nstage()") : source.index('\nif [[ "$ACTION" == mount-cold ||')
    ]
    pending = tmp_path / "pending"
    cold = tmp_path / "cold"
    cold.mkdir()
    script = f"""
set -euo pipefail
STATE={shlex.quote(str(tmp_path))}
PENDING_FILE={shlex.quote(str(pending))}
ROLLBACK_ROOT="$STATE/rollback"
COLD_HOST_PATH={shlex.quote(str(cold))}
COLD_BIND=()
POSTGRES_PRIVATE_IP=10.0.0.2
ROLLBACK_ARMED=0
CURRENT_NAME=postgres
ROLLBACK_NAME=postgres-rollback-pre-ingress
TARGET_IMAGE=jobseek-postgres:16-pgbackrest
actual_image=sha256:0000000000000000000000000000000000000000000000000000000000000000
record() {{ printf '%s\\n' "$*"; }}
fail() {{ exit 90; }}
validate_backup() {{ record validate_backup; }}
validate_container_contract() {{ record validate_container_contract; }}
data_dir() {{ printf '/existing-pgdata'; }}
prepare_cold_mount() {{
  [[ "$*" == '/existing-pgdata postgres 4096' ]] || return 1
  COLD_BIND=(--mount mocked)
}}
cold_mount_spec() {{ :; }}
snapshot_hba() {{ record snapshot_hba; }}
snapshot_feed_role_boundary() {{ :; }}
install() {{ mkdir -p "${{!#}}"; }}
arm_rollback_timer() {{ record arm_rollback_timer; }}
cancel_rollback_timer() {{ record cancel_rollback_timer; }}
write_network_config() {{ record unexpected_network_edit; return 92; }}
write_hba() {{ record unexpected_hba_edit; return 93; }}
run_replacement() {{ record "$@"; }}
verify_local() {{ record verify_local; [[ "$FAIL_READINESS" != 1 ]]; }}
rollback_on_error() {{ record rollback_on_error; [[ -s "$PENDING_FILE" ]]; exit 94; }}
docker() {{
  case "$*" in
    'container inspect postgres-rollback-pre-ingress') return 1 ;;
    *'{{{{.State.Running}}}}') printf false ;;
    *'.Config.Cmd'*) printf '%s\\n' postgres -c 'listen_addresses=10.0.0.2';;
    *'{{{{.Image}}}}'|*'{{{{.Id}}}}') printf '%s\\n' "$actual_image" ;;
    *) record "$*" ;;
  esac
}}
{functions}
stage mount-cold 4096
"""
    accepted = subprocess.run(
        ["bash", "-s"],
        input=script,
        capture_output=True,
        text=True,
        env={**os.environ, "FAIL_READINESS": "0"},
    )
    assert accepted.returncode == 0, accepted.stderr
    expected_actions = [
        "validate_backup",
        "validate_container_contract",
        "snapshot_hba",
        "arm_rollback_timer",
        "rename postgres postgres-rollback-pre-ingress",
        "/existing-pgdata postgres -c listen_addresses=10.0.0.2",
        "verify_local",
        "verify_local",
        "cancel_rollback_timer",
        "Committed PostgreSQL container configuration",
    ]
    assert accepted.stdout.splitlines() == expected_actions
    assert not pending.exists()

    rejected = subprocess.run(
        ["bash", "-s"],
        input=script,
        capture_output=True,
        text=True,
        env={**os.environ, "FAIL_READINESS": "1"},
    )
    assert rejected.returncode == 94, rejected.stderr
    assert rejected.stdout.splitlines()[-1] == "rollback_on_error"
    assert "cancel_rollback_timer" not in rejected.stdout


def test_postgresql_stage_rejects_an_old_hba_before_pending_state(tmp_path: Path) -> None:
    source = (ROOT / "deploy/networking/harden-postgresql.sh").read_text()
    hba_check = source.split("\nsnapshot_rejects_feed_local_login() {\n", 1)[1].split(
        "\n}\n\nsnapshot_feed_role_boundary()", 1
    )[0]
    preflight = source.split("\nsnapshot_feed_role_boundary() {\n", 1)[1].split(
        "\n}\n\nwrite_network_config()", 1
    )[0]
    stage = source.split("\nstage() {\n", 1)[1].split("\n}\n\ncommit()", 1)[0]
    assert stage.index('snapshot_feed_role_boundary "$tx"') < stage.index(
        'printf \'%s\\n\' "$tx" >"${PENDING_FILE}.tmp"'
    )
    transaction = tmp_path / "candidate"
    transaction.mkdir()
    hba = transaction / "pg_hba.conf"
    hba.write_text("local all all trust\n")
    script = f"""
set -euo pipefail
CURRENT_NAME=postgres
fail() {{ exit 90; }}
docker() {{
  [[ "$*" == *"SELECT 1 FROM pg_roles WHERE rolname = 'justup_feed_readonly'"* ]]
  printf '1\\n'
}}
install() {{ local destination="${{!#}}"; touch "$destination"; }}
snapshot_rejects_feed_local_login() {{
{hba_check}
}}
snapshot_feed_role_boundary() {{
{preflight}
}}
snapshot_feed_role_boundary {shlex.quote(str(transaction))}
"""
    rejected = subprocess.run(["bash", "-s"], input=script, capture_output=True, text=True)
    assert rejected.returncode == 90
    assert not (transaction / "feed-role-present").exists()
    hba.write_text("local all all trust\nlocal all justup_feed_readonly reject\n")
    reversed_order = subprocess.run(["bash", "-s"], input=script, capture_output=True, text=True)
    assert reversed_order.returncode == 90
    assert not (transaction / "feed-role-present").exists()
    hba.write_text("local all justup_feed_readonly reject\nlocal all all trust\n")
    accepted = subprocess.run(["bash", "-s"], input=script, capture_output=True, text=True)
    assert accepted.returncode == 0, accepted.stderr
    assert (transaction / "feed-role-present").exists()


def test_ingress_transport_executes_only_verified_root_owned_payloads() -> None:
    transport = INGRESS_TRANSPORT.read_text(encoding="utf-8")

    assert "/var/lib/jobseek-ingress/staging/" in transport
    assert "install -d -o root -g root -m 0700" in transport
    assert '[[ -d "$directory" && ! -L "$directory" ]]' in transport
    assert "stat -c '%u:%g:%a'" in transport
    assert "== 0:0:700" in transport
    assert '[[ ! -e "$stage" && ! -L "$stage" ]]' in transport
    assert 'find "$stage" -xdev -type l -print -quit' in transport
    assert "! -user root -o ! -group root" in transport
    assert r"! \( -type d -o -type f \)" in transport
    assert "-type d ! -perm 0700" in transport
    assert '[[ -f "$payload" && ! -L "$payload" ]]' in transport
    assert 'sha256sum "$payload"' in transport
    assert 'bash --noprofile --norc "${payloads[0]}"' in transport
    assert 'bash --noprofile --norc "${payloads[1]}"' in transport
    assert 'bash --noprofile --norc "$verifier"' in transport
    assert "tar --create --gzip --file -" in transport
    assert "tar --extract --gzip --file - --directory '$stage'" in transport


def test_ingress_transport_preserves_transactional_order_and_fail_closed_rollback() -> None:
    transport = INGRESS_TRANSPORT.read_text(encoding="utf-8")
    workflow = INGRESS_WORKFLOW.read_text(encoding="utf-8")

    assert transport.index('"${payloads[0]}" stage "$role"') < transport.index(
        '"${payloads[1]}" stage'
    )
    assert transport.index('"${payloads[1]}" stage') < transport.index(
        'python3 "${payloads[3]}" \\\n  --role "$role"'
    )
    assert transport.index("jobseek-postgresql-network rollback") < transport.index(
        "jobseek-ingress-baseline rollback"
    )
    assert transport.index('jobseek-ingress-baseline commit "$role"') < transport.index(
        "jobseek-postgresql-network commit"
    )
    assert workflow.index("host-stage-or-audit:") < workflow.index("validate-private-paths:")
    assert workflow.index("validate-private-paths:") < workflow.index("commit-hosts:")
    assert workflow.index("commit-hosts:") < workflow.index("provider-firewall:")
    assert "needs: host-stage-or-audit" in _workflow_job(workflow, "validate-private-paths")
    assert "needs: validate-private-paths" in _workflow_job(workflow, "commit-hosts")
    assert "needs: commit-hosts" in _workflow_job(workflow, "provider-firewall")

    rollback = transport.split("<<'REMOTE_ROLLBACK'", 1)[1].split("REMOTE_ROLLBACK", 1)[0]
    assert "set -euo pipefail" in rollback
    assert "rollback_status=0" in rollback
    assert rollback.count("|| rollback_status=$?") == 2
    assert rollback.index("jobseek-postgresql-network rollback") < rollback.index(
        "jobseek-ingress-baseline rollback"
    )
    assert 'exit "$rollback_status"' in rollback


def test_web_postgresql_firewall_is_separate_and_attaches_only_to_database_host(
    tmp_path: Path,
) -> None:
    class WithBaseline(StatefulFirewallClient):
        def __init__(self):
            super().__init__()
            self.baseline = {
                "id": 88,
                "name": firewall.FIREWALL_NAME,
                "labels": {"owner": firewall.OWNER_LABEL},
                "rules": firewall._desired_rules(),
                "applied_to": [{"type": "server", "server": {"id": n}} for n in [1, 2, 3]],
            }
            self.requests = []

        def request(self, method, path, **kwargs):
            self.requests.append((method, path))
            if method == "GET" and path == "/firewalls?per_page=50":
                return {"firewalls": [self.baseline] + ([self.firewall] if self.firewall else [])}
            return super().request(method, path, **kwargs)

    client = WithBaseline()
    import copy

    before = copy.deepcopy(client.baseline)
    policy = firewall.web_postgresql_policy()
    state = tmp_path / "web.json"
    result = firewall.apply(client, {"postgresql": {"id": 2}}, state, policy=policy)
    assert (
        result["target_count"] == 1
        and result["desired_rules_exact"]
        and result["target_coverage_exact"]
    )
    assert client.firewall["rules"] == [
        {
            "direction": "in",
            "protocol": "tcp",
            "port": "5433",
            "source_ips": ["0.0.0.0/0"],
            "description": "Jobseek web PostgreSQL TLS/SCRAM",
        }
    ]
    assert client.firewall["applied_to"] == [{"type": "server", "server": {"id": 2}}]
    with pytest.raises(firewall.IngressError, match="different firewall policy"):
        firewall.rollback(client, state)
    assert client.baseline == before
    assert not any("/88" in path for _, path in client.requests)
    firewall.rollback(client, state, policy=policy)
    assert client.firewall is None and client.baseline == before


def test_external_web_ingress_never_relaxes_private_crawler_database(monkeypatch):
    targets = {
        "crawler": _server(1, "crawler", "192.0.2.1", "10.0.0.2"),
        "postgresql": _server(2, "postgresql", "192.0.2.2", "10.0.0.3"),
        "typesense": _server(3, "typesense", "192.0.2.3", "10.0.0.4"),
    }
    monkeypatch.setattr(
        firewall,
        "_probe_port",
        lambda address, port: port == 22 or (address == "192.0.2.2" and port == 5433),
    )
    assert firewall.verify_external(targets, web_postgresql=True)["compliant"]
    with pytest.raises(firewall.IngressError):
        firewall.verify_external(targets)
    monkeypatch.setattr(
        firewall,
        "_probe_port",
        lambda address, port: port == 22 or (address == "192.0.2.2" and port in [5432, 5433]),
    )
    with pytest.raises(firewall.IngressError):
        firewall.verify_external(targets, web_postgresql=True)


def test_host_policy_preserves_only_the_declared_web_tls_port():
    status = "Status: active\nDefault: deny (incoming), allow (outgoing), disabled (routed)\n"
    added = (
        "ufw allow 22/tcp\nufw allow from 10.0.0.2 to any port 5432 proto tcp\nufw allow 5433/tcp\n"
    )
    crawler = conformance._private_address("10.0.0.2")
    assert not conformance._ufw_state(status, added, "postgresql", crawler)["compliant"]
    assert conformance._ufw_state(status, added, "postgresql", crawler, web_postgresql=True)[
        "compliant"
    ]
    assert not conformance._ufw_state(
        status, added + "ufw allow 5434/tcp\n", "postgresql", crawler, web_postgresql=True
    )["compliant"]


def test_crawler_database_selection_uses_its_exact_container_name(monkeypatch):
    calls = []

    def run(command):
        calls.append(command)
        assert command == ["docker", "inspect", "--format", "{{.State.Running}}", "postgres"]
        return conformance.CommandResult(0, "true\n")

    monkeypatch.setattr(conformance, "_run", run)
    assert conformance._postgres_container() == "postgres"
    assert len(calls) == 1


def test_web_database_needs_verified_tls_and_strong_hba(monkeypatch):
    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def sendall(self, data):
            assert data == b"\x00\x00\x00\x08\x04\xd2\x16\x2f"

        def recv(self, _):
            return b"S"

    class Context:
        def wrap_socket(self, connection, *, server_hostname):
            assert server_hostname == "web-postgres.jseek.co"
            return connection

    monkeypatch.setattr(conformance.ssl, "create_default_context", lambda: Context())
    monkeypatch.setattr(
        conformance.socket, "create_connection", lambda *args, **kwargs: Connection()
    )
    monkeypatch.setattr(conformance, "_run", lambda _: conformance.CommandResult(0, "t\n"))
    assert conformance._web_postgresql_state()["compliant"]
    monkeypatch.setattr(conformance, "_run", lambda _: conformance.CommandResult(0, "f\n"))
    assert not conformance._web_postgresql_state()["compliant"]

    def bad_certificate():
        raise conformance.ssl.SSLError("fixture certificate invalid")

    monkeypatch.setattr(conformance.ssl, "create_default_context", bad_certificate)
    monkeypatch.setattr(conformance, "_run", lambda _: conformance.CommandResult(0, "t\n"))
    assert not conformance._web_postgresql_state()["compliant"]
