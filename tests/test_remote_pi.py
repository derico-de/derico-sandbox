import json
from pathlib import Path

import pytest

from sandboxsh import remote_pi, security
from sandboxsh.cli import cli
from sandboxsh.config import FirewallEntry, load_config
from sandboxsh.errors import SandboxshError
from sandboxsh.incus import Incus
from sandboxsh.process import Result


class FakeRunner:
    def __init__(self):
        self.commands = []

    def run(self, command, **kwargs):
        self.commands.append(list(command))
        return Result("", "", 0)


def test_gateway_is_opt_in():
    assert remote_pi.load_gateway() is None
    assert remote_pi.gateway_endpoints() == ()


@pytest.mark.parametrize("address", ["0.0.0.0", "127.0.0.1", "::1", "8.8.8.8", "239.1.1.1"])
def test_gateway_refuses_non_bridge_addresses(address):
    with pytest.raises(SandboxshError):
        remote_pi.Gateway(address, 3001, 3000)


def test_setup_binds_only_bridge_and_preserves_unchanged_connections(tmp_path, monkeypatch):
    proxy = tmp_path / "systemd-socket-proxyd"
    proxy.touch()
    monkeypatch.setattr(remote_pi, "PROXY", proxy)
    runner = FakeRunner()
    gateway = remote_pi.Gateway("10.138.35.1", 3001, 3000)

    remote_pi.setup_gateway(gateway, runner)
    assert remote_pi.load_gateway() == gateway
    assert gateway.url == "http://10.138.35.1:3001"
    assert remote_pi.gateway_endpoints() == (
        FirewallEntry("10.138.35.1", (3001,), allow_private=True),
    )
    unit_dir = Path(remote_pi.config_home()) / "systemd" / "user"
    socket = (unit_dir / "sandboxsh-remote-pi.socket").read_text()
    service = (unit_dir / "sandboxsh-remote-pi.service").read_text()
    assert "ListenStream=10.138.35.1:3001" in socket
    assert "0.0.0.0" not in socket
    assert "127.0.0.1:3000" in service
    assert "sudo" not in str(runner.commands)

    runner.commands.clear()
    remote_pi.setup_gateway(gateway, runner)
    assert runner.commands == [
        ["systemctl", "--user", "enable", "--now", "sandboxsh-remote-pi.socket"]
    ]


def test_gateway_egress_is_exactly_one_private_address_and_port(tmp_path, monkeypatch):
    path = tmp_path / ".sandboxsh.json"
    path.write_text(json.dumps({"name": "demo", "dirs": ["."]}))
    gateway = remote_pi.Gateway("10.138.35.1", 3001, 3000)
    monkeypatch.setattr(security, "DEFAULT_ENDPOINTS", ())
    monkeypatch.setattr(security, "host_endpoints", lambda: ())
    monkeypatch.setattr(remote_pi, "load_gateway", lambda: gateway)

    policy = security.build_acl_policy(load_config(path))

    assert policy.document["egress"] == [
        {
            "action": "allow",
            "state": "enabled",
            "description": "sandboxsh resolved allowlist",
            "destination": "10.138.35.1/32",
            "protocol": "tcp",
            "destination_port": "3001",
        }
    ]


def test_guest_sync_is_opt_in_and_installs_persistent_vm_local_state(tmp_path, monkeypatch):
    from fakes import KeyedRunner

    path = tmp_path / ".sandboxsh.json"
    path.write_text(json.dumps({"name": "demo", "dirs": ["."]}))
    project = load_config(path)
    runner = KeyedRunner()
    incus = Incus(runner)
    incus.configure_remote_pi(project)
    assert not runner.commands

    monkeypatch.setattr("sandboxsh.incus.load_gateway", lambda: remote_pi.Gateway("10.1.2.1"))
    incus.configure_remote_pi(project)

    command = runner.operations()[0]
    assert command[:5] == ["exec", project.instance_name, "--", "bash", "-c"]
    assert "RequiresMountsFor=/home/dev/.pi" in runner.kwargs[0]["input_text"]
    assert "systemctl enable sandboxsh-remote-pi.service" in runner.kwargs[0]["input_text"]
    assert json.loads(command[-1]) == {"relay": "http://10.1.2.1:3001"}
    assert "mount --bind" in runner.kwargs[0]["input_text"]


def test_gateway_command_uses_detected_bridge_without_a_project(tmp_path, monkeypatch):
    from click.testing import CliRunner

    runner = FakeRunner()
    proxy = tmp_path / "proxy"
    proxy.touch()
    monkeypatch.setattr(remote_pi, "PROXY", proxy)
    monkeypatch.setattr("sandboxsh.cli.Runner", lambda: runner)
    monkeypatch.setattr(Incus, "verify_host_access", lambda self: None)
    monkeypatch.setattr(Incus, "default_network", lambda self: "incusbr-1000")
    monkeypatch.setattr(Incus, "bridge_gateway", lambda self, network: "10.138.35.1")

    result = CliRunner().invoke(cli, ["remote-pi-gateway"])

    assert result.exit_code == 0, result.output
    assert "http://10.138.35.1:3001" in result.output
    assert "refresh-firewall" in result.output
    assert remote_pi.load_gateway().address == "10.138.35.1"


def test_refresh_all_visits_only_managed_configs(tmp_path, monkeypatch):
    from click.testing import CliRunner

    paths = []
    records = []
    for name in ("one", "two"):
        root = tmp_path / name
        root.mkdir()
        path = root / ".sandboxsh.json"
        path.write_text(json.dumps({"name": name, "dirs": ["."]}))
        paths.append(path)
        records.append(
            {
                "name": load_config(path).instance_name,
                "config": {"user.sandboxsh.config": str(path)},
            }
        )
    records.append({"name": "ss-unmanaged", "config": {}})
    visited = []
    monkeypatch.setattr(Incus, "verify_host_access", lambda self: None)
    monkeypatch.setattr(Incus, "list_instances", lambda self, prefix: records)
    monkeypatch.setattr(
        "sandboxsh.cli._refresh_firewall", lambda ctx, cfg: visited.append(cfg.path)
    )

    result = CliRunner().invoke(cli, ["refresh-firewall", "--all"])

    assert result.exit_code == 0, result.output
    assert visited == paths


def test_refresh_all_refuses_a_renamed_project_config(tmp_path, monkeypatch):
    from click.testing import CliRunner

    path = tmp_path / ".sandboxsh.json"
    path.write_text(json.dumps({"name": "renamed", "dirs": ["."]}))
    records = [{"name": "ss-old-name", "config": {"user.sandboxsh.config": str(path)}}]
    monkeypatch.setattr(Incus, "verify_host_access", lambda self: None)
    monkeypatch.setattr(Incus, "list_instances", lambda self, prefix: records)

    result = CliRunner().invoke(cli, ["refresh-firewall", "--all"])

    assert result.exit_code == 1
    assert "no longer matches VM" in result.output


def test_malformed_gateway_configuration_fails_closed(tmp_path, monkeypatch):
    directory = tmp_path / "sandboxsh"
    directory.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    (directory / "remote-pi.json").write_text('{"address":"0.0.0.0"}')
    with pytest.raises(SandboxshError, match="remote-pi"):
        remote_pi.load_gateway()
