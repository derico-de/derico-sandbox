import json
import os
from pathlib import Path

import pytest

from sandboxsh import security
from sandboxsh.config import load_config
from sandboxsh.errors import SandboxshError
from sandboxsh.incus import (
    PIN_BEGIN,
    PIN_END,
    Incus,
    acl_project_lookup_is_broken,
    host_instruction_source,
    host_skill_sources,
    parse_server_version,
)
from sandboxsh.process import Result
from sandboxsh.security import AclPolicy


class FakeRunner:
    def __init__(self, responses=None):
        self.commands = []
        self.responses = list(responses or [])

    def run(self, command, **kwargs):
        self.commands.append((list(command), kwargs))
        if self.responses:
            return self.responses.pop(0)
        return Result("", "", 0)


def config(tmp_path: Path):
    path = tmp_path / ".sandboxsh.json"
    path.write_text(json.dumps({"name": "demo", "dirs": ["."]}))
    return load_config(path)


def test_every_incus_command_forces_local_restricted_project() -> None:
    runner = FakeRunner()
    incus = Incus(runner)

    incus.command("info")

    assert runner.commands[0][0][:4] == [
        "incus",
        "--force-local",
        "--project",
        f"user-{os.getuid()}",
    ]
    assert runner.commands[0][1]["env"]["INCUS_CONF"].endswith("/sandboxsh/incus-client")


def test_ensure_time_sync_installs_and_enables_timesyncd() -> None:
    runner = FakeRunner()
    incus = Incus(runner)

    incus._ensure_time_sync("ss-demo-1234")

    command, _kwargs = runner.commands[0]
    assert command[:4] == ["incus", "--force-local", "--project", f"user-{os.getuid()}"]
    assert command[4:7] == ["exec", "ss-demo-1234", "--"]
    script = command[-1]
    assert "systemd-timesyncd" in script
    assert "systemctl enable --now systemd-timesyncd.service" in script
    assert "timedatectl set-ntp true" in script


def test_verify_host_access_requires_incus_user_network_project() -> None:
    project = f"user-{os.getuid()}"
    runner = FakeRunner(
        [
            Result(json.dumps([{"name": project}]), "", 0),
            Result("true\n", "", 0),
            Result("true\n", "", 0),
        ]
    )

    try:
        Incus(runner).verify_host_access()
    except SandboxshError as exc:
        assert "features.networks=false" in str(exc)
    else:
        raise AssertionError("unsupported project-local networking was accepted")


def _host_access_responses(version: str | None) -> list[Result]:
    project = f"user-{os.getuid()}"
    responses = [
        Result(json.dumps([{"name": project}]), "", 0),
        Result("true\n", "", 0),
        Result("false\n", "", 0),
    ]
    if version is None:
        responses.append(Result("", "not found", 1))
    else:
        responses.append(Result(json.dumps({"environment": {"server_version": version}}), "", 0))
    return responses


def test_acl_project_lookup_is_broken_before_the_upstream_fixes() -> None:
    broken = ("5.21.2", "6.0.0", "6.0.4", "6.0.5", "6.14.0", "6.21.0")
    fixed = ("6.0.6", "6.0.7", "6.22.0", "6.23.0", "7.0.0")

    for version in broken:
        assert acl_project_lookup_is_broken(parse_server_version(version)), version
    for version in fixed:
        assert not acl_project_lookup_is_broken(parse_server_version(version)), version


def test_verify_host_access_rejects_daemon_that_cannot_apply_the_acl() -> None:
    runner = FakeRunner(_host_access_responses("6.0.4"))

    try:
        Incus(runner).verify_host_access()
    except SandboxshError as exc:
        assert "6.0.4" in str(exc)
        assert "Network ACL not found" in str(exc)
    else:
        raise AssertionError("a daemon that cannot enforce the NIC ACL was accepted")


def test_verify_host_access_accepts_a_patched_daemon() -> None:
    runner = FakeRunner(_host_access_responses("6.0.6"))

    assert Incus(runner).verify_host_access() == f"user-{os.getuid()}"
    assert all(kwargs["timeout"] == 30 for _, kwargs in runner.commands)


def test_verify_host_access_tolerates_an_unreadable_daemon_version() -> None:
    runner = FakeRunner(_host_access_responses(None))

    assert Incus(runner).verify_host_access() == f"user-{os.getuid()}"


def test_host_acl_name_is_user_scoped_and_bounded(tmp_path: Path) -> None:
    acl = Incus(FakeRunner())._host_acl_name(config(tmp_path))

    assert acl.startswith(f"acl-u{os.getuid()}-")
    assert len(acl) <= 63


def test_acl_management_uses_admin_default_network_project(tmp_path: Path, monkeypatch) -> None:
    class AclRunner(FakeRunner):
        def run(self, command, **kwargs):
            self.commands.append((list(command), kwargs))
            operation = list(command)[4:]
            if operation[:4] == ["profile", "device", "get", "default"]:
                return Result("incusbr-1000\n", "", 0)
            if operation[:3] == ["network", "get", "incusbr-1000"]:
                return Result("10.10.10.1/24\n", "", 0)
            return Result("", "", 0)

    monkeypatch.setattr(security, "DEFAULT_ENDPOINTS", ())
    runner = AclRunner()
    incus = Incus(runner)
    project = config(tmp_path)

    incus.apply_acl(project)

    acl = incus._host_acl_name(project)
    commands = [command for command, _ in runner.commands]
    assert [
        "sudo",
        "incus",
        "--force-local",
        "--project",
        "default",
        "network",
        "acl",
        "create",
        acl,
    ] in commands
    query = next(command for command in commands if "query" in command)
    assert query[:7] == ["sudo", "incus", "--force-local", "query", "-X", "PUT", "-d"]
    assert query[-1] == f"/1.0/network-acls/{acl}?project=default"


def test_apply_acl_reuses_stale_acl_when_create_reports_exists(tmp_path: Path, monkeypatch) -> None:
    class StaleAclRunner(FakeRunner):
        def run(self, command, **kwargs):
            self.commands.append((list(command), kwargs))
            operation = list(command)[4:]
            if operation[:4] == ["profile", "device", "get", "default"]:
                return Result("incusbr-1000\n", "", 0)
            if operation[:3] == ["network", "get", "incusbr-1000"]:
                return Result("10.10.10.1/24\n", "", 0)
            if command[:3] == ["sudo", "incus", "--force-local"] and "create" in command:
                return Result("", "Error: The network ACL already exists", 1)
            return Result("", "", 0)

    monkeypatch.setattr(security, "DEFAULT_ENDPOINTS", ())
    runner = StaleAclRunner()
    incus = Incus(runner)

    incus.apply_acl(config(tmp_path))

    assert any("query" in command for command, _ in runner.commands)


def test_blocked_forwarding_is_reported_with_the_bridge_and_a_remedy() -> None:
    class ForwardRunner(FakeRunner):
        def run(self, command, **kwargs):
            self.commands.append((list(command), kwargs))
            if command[4:5] == ["FORWARD"]:
                return Result("-P FORWARD DROP\n-A FORWARD -j DOCKER-USER\n", "", 0)
            return Result("-N DOCKER-USER\n-A DOCKER-USER -j RETURN\n", "", 0)

    remedy = Incus(ForwardRunner()).blocked_forwarding_remedy("incusbr-1000")

    assert remedy is not None
    assert "sudo iptables -I DOCKER-USER -i incusbr-1000 -j ACCEPT" in remedy


def test_forwarding_check_passes_once_the_bridge_is_accepted() -> None:
    # Whichever tool wrote it: a hand-written DOCKER-USER rule or `ufw route allow`.
    class AcceptedRunner(FakeRunner):
        def __init__(self, accept):
            super().__init__()
            self.accept = accept

        def run(self, command, **kwargs):
            self.commands.append((list(command), kwargs))
            if command[4:5] == ["FORWARD"]:
                return Result("-P FORWARD DROP\n-A FORWARD -j DOCKER-USER\n", "", 0)
            return Result(self.accept, "", 0)

    for accept in (
        "-A DOCKER-USER -i incusbr-1000 -j ACCEPT\n",
        "-A ufw-user-forward -i incusbr-1000 -j ACCEPT\n",
    ):
        runner = AcceptedRunner(accept)
        assert Incus(runner).blocked_forwarding_remedy("incusbr-1000") is None


def test_forwarding_check_ignores_an_accept_for_another_bridge() -> None:
    class OtherBridgeRunner(FakeRunner):
        def run(self, command, **kwargs):
            self.commands.append((list(command), kwargs))
            if command[4:5] == ["FORWARD"]:
                return Result("-P FORWARD DROP\n", "", 0)
            return Result("-A DOCKER-USER -i incusbr-10001 -j ACCEPT\n", "", 0)

    assert Incus(OtherBridgeRunner()).blocked_forwarding_remedy("incusbr-1000") is not None


def test_forwarding_check_is_silent_without_privileges_or_iptables() -> None:
    runner = FakeRunner([Result("", "sudo: a password is required", 1)])

    assert Incus(runner).blocked_forwarding_remedy("incusbr-1000") is None


def test_forwarding_check_accepts_a_permissive_policy() -> None:
    runner = FakeRunner([Result("-P FORWARD ACCEPT\n", "", 0)])

    assert Incus(runner).blocked_forwarding_remedy("incusbr-1000") is None


def test_pin_allowlist_writes_the_host_resolved_addresses() -> None:
    runner = FakeRunner()
    policy = AclPolicy(
        document={},
        resolutions={
            "download.docker.com": ("18.0.0.1", "18.0.0.2", "2600::1"),
            "10.8.0.0/24": ("10.8.0.0/24",),
        },
        unresolved_defaults=(),
    )

    Incus(runner).pin_allowlist(policy, instance="ss-demo")

    command = runner.commands[0][0]
    assert command[4:7] == ["exec", "ss-demo", "--"]
    # IPv6 edges are dropped while a usable IPv4 address exists: a name answered
    # from /etc/hosts never falls back to DNS for the other family.
    assert command[-1].splitlines() == [
        PIN_BEGIN,
        "18.0.0.1 download.docker.com",
        "18.0.0.2 download.docker.com",
        PIN_END,
    ]
    # A stale block must not accumulate across refreshes.
    assert f"sed -i '/{PIN_BEGIN}/,/{PIN_END}/d' /etc/hosts" in command[7 + 2]


def test_pin_allowlist_keeps_ipv6_only_endpoints() -> None:
    runner = FakeRunner()
    policy = AclPolicy(
        document={}, resolutions={"v6.example": ("2600::1",)}, unresolved_defaults=()
    )

    Incus(runner).pin_allowlist(policy, instance="ss-demo")

    assert "2600::1 v6.example" in runner.commands[0][0][-1]


def test_pin_allowlist_adds_short_name_alias_for_tailscale_magicdns() -> None:
    runner = FakeRunner()
    policy = AclPolicy(
        document={},
        resolutions={
            "powerman.adal-gorgon.ts.net": ("100.102.34.89",),
            "api.github.com": ("140.82.121.6",),
        },
        unresolved_defaults=(),
    )

    Incus(runner).pin_allowlist(policy, instance="ss-demo")

    lines = runner.commands[0][0][-1].splitlines()
    # The FQDN and its short name share one /etc/hosts line.
    assert "100.102.34.89 powerman.adal-gorgon.ts.net powerman" in lines
    # Non-tailnet hosts are not given a short-name alias.
    assert "140.82.121.6 api.github.com" in lines
    assert not any(" api " in line for line in lines)


def test_unpin_allowlist_removes_only_the_managed_block() -> None:
    runner = FakeRunner()

    Incus(runner).unpin_allowlist("ss-demo")

    command = runner.commands[0][0]
    assert command[4:] == [
        "exec",
        "ss-demo",
        "--",
        "sed",
        "-i",
        f"/{PIN_BEGIN}/,/{PIN_END}/d",
        "/etc/hosts",
    ]


def test_detach_acl_clears_only_the_acl_reference_on_the_nic() -> None:
    runner = FakeRunner()
    incus = Incus(runner)

    incus.detach_acl("sandboxsh-cache-abc")

    assert runner.commands[0][0][4:] == [
        "config",
        "device",
        "unset",
        "sandboxsh-cache-abc",
        "eth0",
        "security.acls",
    ]


def test_detach_acl_is_idempotent_when_the_instance_is_gone() -> None:
    runner = FakeRunner([Result("", "Error: Instance not found", 1)])
    incus = Incus(runner)

    incus.detach_acl("sandboxsh-cache-abc")

    assert runner.commands[0][1]["check"] is False


def test_detach_acl_preserves_unexpected_errors() -> None:
    runner = FakeRunner([Result("", "permission denied", 1)])
    incus = Incus(runner)

    try:
        incus.detach_acl("sandboxsh-cache-abc")
    except SandboxshError as exc:
        assert "permission denied" in str(exc)
    else:
        raise AssertionError("unexpected ACL detach error was suppressed")


def test_delete_acl_uses_admin_default_network_project(tmp_path: Path) -> None:
    runner = FakeRunner()
    incus = Incus(runner)
    project = config(tmp_path)

    incus.delete_acl(project)

    query = runner.commands[0][0]
    assert query[:6] == ["sudo", "incus", "--force-local", "query", "-X", "DELETE"]
    assert query[-1] == (f"/1.0/network-acls/{incus._host_acl_name(project)}?project=default")


def test_delete_acl_is_idempotent_without_listing(tmp_path: Path) -> None:
    runner = FakeRunner([Result("", "Error: Network ACL not found", 1)])
    incus = Incus(runner)

    incus.delete_acl(config(tmp_path))

    assert runner.commands[0][0][:6] == [
        "sudo",
        "incus",
        "--force-local",
        "query",
        "-X",
        "DELETE",
    ]
    assert runner.commands[0][1]["check"] is False


def test_delete_acl_preserves_unexpected_errors(tmp_path: Path) -> None:
    runner = FakeRunner([Result("", "permission denied", 1)])
    incus = Incus(runner)

    try:
        incus.delete_acl(config(tmp_path))
    except SandboxshError as exc:
        assert "permission denied" in str(exc)
    else:
        raise AssertionError("unexpected ACL deletion error was suppressed")


def test_guest_ip_uses_eth0_not_docker0(tmp_path: Path) -> None:
    payload = [
        {
            "name": config(tmp_path).instance_name,
            "state": {
                "network": {
                    "docker0": {
                        "addresses": [
                            {"family": "inet", "scope": "global", "address": "172.17.0.1"}
                        ]
                    },
                    "eth0": {
                        "addresses": [
                            {"family": "inet", "scope": "global", "address": "10.25.0.42"}
                        ]
                    },
                }
            },
        }
    ]
    runner = FakeRunner([Result(json.dumps(payload), "", 0)])

    assert Incus(runner).guest_ip(config(tmp_path)) == "10.25.0.42"


@pytest.mark.parametrize("status", ("Running", "Stopped"))
def test_start_waits_for_agent_even_when_vm_is_already_running(
    tmp_path: Path, monkeypatch, status: str
) -> None:
    project = config(tmp_path)
    runner = FakeRunner(
        [
            Result(json.dumps([{"name": project.instance_name, "status": status}]), "", 0),
            *([Result("", "", 0)] if status == "Stopped" else []),
            Result("", "Error: VM agent isn't currently running", 1),
            Result("", "", 0),
        ]
    )
    monkeypatch.setattr("sandboxsh.incus.time.sleep", lambda seconds: None)

    Incus(runner).start(project)

    operations = [command[4:] for command, _ in runner.commands]
    assert operations.count(["start", project.instance_name]) == (status == "Stopped")
    assert operations[-2:] == [["exec", project.instance_name, "--", "true"]] * 2


def test_control_plane_queries_have_a_timeout(tmp_path: Path) -> None:
    runner = FakeRunner([Result("[]", "", 0)])

    assert Incus(runner).instance_status(config(tmp_path).instance_name) is None

    assert runner.commands[0][1]["timeout"] == 30


@pytest.mark.parametrize("wait_for", ("agent", "mount"))
def test_guest_wait_is_bounded_even_if_a_probe_hangs(monkeypatch, wait_for: str) -> None:
    from sandboxsh.errors import CommandTimeoutError

    clock = [0.0]

    class HangingRunner(FakeRunner):
        def run(self, command, **kwargs):
            self.commands.append((list(command), kwargs))
            clock[0] += kwargs["timeout"]
            raise CommandTimeoutError(list(command), kwargs["timeout"])

    runner = HangingRunner()
    monkeypatch.setattr("sandboxsh.incus.time.monotonic", lambda: clock[0])

    def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr("sandboxsh.incus.time.sleep", sleep)
    incus = Incus(runner)

    with pytest.raises(SandboxshError, match="timed out waiting"):
        if wait_for == "agent":
            incus.wait_for_agent("ss-demo", timeout=15)
        else:
            incus.wait_for_mount("ss-demo", "/agent-creds", timeout=15)

    assert clock[0] == 15
    assert [kwargs["timeout"] for _, kwargs in runner.commands] == [10, 3]


def test_agent_wait_retries_a_probe_timeout_then_recovers(monkeypatch) -> None:
    from sandboxsh.errors import CommandTimeoutError

    class RecoveringRunner(FakeRunner):
        def run(self, command, **kwargs):
            if not self.commands:
                self.commands.append((list(command), kwargs))
                raise CommandTimeoutError(list(command), kwargs["timeout"])
            return super().run(command, **kwargs)

    runner = RecoveringRunner()
    monkeypatch.setattr("sandboxsh.incus.time.sleep", lambda seconds: None)

    Incus(runner).wait_for_agent("ss-demo")

    assert len(runner.commands) == 2


def test_stop_is_idempotent_for_stopped_instance(tmp_path: Path) -> None:
    project = config(tmp_path)
    payload = json.dumps([{"name": project.instance_name, "status": "Stopped"}])
    runner = FakeRunner([Result(payload, "", 0)])
    incus = Incus(runner)

    incus.stop(project)

    assert len(runner.commands) == 1
    assert "stop" not in runner.commands[0][0]


def test_lifecycle_query_errors_do_not_look_like_absence(tmp_path: Path) -> None:
    runner = FakeRunner([Result("", "permission denied", 1)])
    incus = Incus(runner)

    try:
        incus.stop(config(tmp_path))
    except SandboxshError as exc:
        assert "permission denied" in str(exc)
    else:
        raise AssertionError("query error was treated as an absent instance")


def test_bridge_gateway_falls_back_to_the_host_when_incus_hides_it(tmp_path: Path) -> None:
    # A restricted project sees the network but not its config, so the address
    # lookup answers with nothing even though the bridge is up on the host.
    runner = FakeRunner(
        [
            Result("", "", 0),
            Result(
                "26: incusbr-1000    inet 10.138.35.1/24 brd 10.138.35.255 "
                "scope global incusbr-1000\\       valid_lft forever preferred_lft forever\n",
                "",
                0,
            ),
        ]
    )

    gateway = Incus(runner).bridge_gateway("incusbr-1000")

    assert gateway == "10.138.35.1"
    assert runner.commands[1][0] == ["ip", "-4", "-o", "addr", "show", "dev", "incusbr-1000"]


def test_bridge_gateway_prefers_what_incus_reports(tmp_path: Path) -> None:
    runner = FakeRunner([Result("10.138.35.1/24\n", "", 0)])

    assert Incus(runner).bridge_gateway("incusbr-1000") == "10.138.35.1"
    # The kernel is only consulted when Incus has no usable answer.
    assert len(runner.commands) == 1


def test_bridge_gateway_stays_none_when_the_bridge_has_no_address(tmp_path: Path) -> None:
    runner = FakeRunner([Result("none\n", "", 0), Result("", "", 1)])

    assert Incus(runner).bridge_gateway("incusbr-1000") is None


def guest_record(instance: str, interfaces: dict) -> Result:
    return Result(
        json.dumps([{"name": instance, "status": "Running", "state": {"network": interfaces}}]),
        "",
        0,
    )


DOCKER_BRIDGES = {
    "lo": {
        "hwaddr": "",
        "addresses": [{"family": "inet", "scope": "local", "address": "127.0.0.1"}],
    },
    "docker0": {
        "hwaddr": "02:42:9a:11:22:33",
        "addresses": [{"family": "inet", "scope": "global", "address": "172.17.0.1"}],
    },
    "br-1a2b3c": {
        "hwaddr": "02:42:aa:bb:cc:dd",
        "addresses": [{"family": "inet", "scope": "global", "address": "172.18.0.1"}],
    },
    "enp5s0": {
        "hwaddr": "10:66:6a:de:5c:2d",
        "addresses": [{"family": "inet", "scope": "global", "address": "10.138.35.7"}],
    },
}


def test_guest_ip_matches_the_nic_mac_not_the_device_name(tmp_path: Path) -> None:
    # The agent reports the guest's own interface names, so there is no `eth0`.
    project = config(tmp_path)
    runner = FakeRunner(
        [guest_record(project.instance_name, DOCKER_BRIDGES), Result("10:66:6A:DE:5C:2D\n", "", 0)]
    )

    assert Incus(runner).guest_ip(project) == "10.138.35.7"


def test_guest_ip_never_returns_a_docker_bridge(tmp_path: Path) -> None:
    # Without a recorded MAC, name order would otherwise pick docker0, whose
    # address the host cannot reach.
    project = config(tmp_path)
    runner = FakeRunner([guest_record(project.instance_name, DOCKER_BRIDGES), Result("", "", 1)])

    assert Incus(runner).guest_ip(project) == "10.138.35.7"


def test_guest_ip_is_none_before_the_bridge_address_is_leased(tmp_path: Path) -> None:
    interfaces = {"enp5s0": {"hwaddr": "10:66:6a:de:5c:2d", "addresses": []}}
    project = config(tmp_path)
    runner = FakeRunner(
        [guest_record(project.instance_name, interfaces), Result("10:66:6a:de:5c:2d\n", "", 0)]
    )

    assert Incus(runner).guest_ip(project) is None


def instance_with_devices(instance: str, devices: dict) -> Result:
    return Result(json.dumps([{"name": instance, "devices": devices}]), "", 0)


def workspace_device(project, index: int = 0) -> dict:
    mount = project.mounts[index]
    return {"type": "disk", "source": str(mount.source), "path": mount.target}


def test_sync_mounts_is_a_no_op_when_devices_already_match(tmp_path: Path) -> None:
    project = config(tmp_path)
    runner = FakeRunner(
        [instance_with_devices(project.instance_name, {"workspace-0": workspace_device(project)})]
    )

    attached, removed = Incus(runner).sync_mounts(project)

    assert attached == () and removed == ()
    assert len(runner.commands) == 1  # only the instance lookup


def test_sync_mounts_attaches_new_and_drops_stale_devices(tmp_path: Path) -> None:
    project = config(tmp_path)
    stale = {"type": "disk", "source": "/somewhere/else", "path": "/gone"}
    runner = FakeRunner([instance_with_devices(project.instance_name, {"workspace-7": stale})])

    attached, removed = Incus(runner).sync_mounts(project)

    assert attached == (project.mounts[0].target,)
    assert removed == ("/gone",)
    operations = [command[4:] for command, _ in runner.commands[1:]]
    assert operations[0][:4] == ["config", "device", "remove", project.instance_name]
    assert operations[1][:6] == [
        "config",
        "device",
        "add",
        project.instance_name,
        "workspace-0",
        "disk",
    ]
    assert f"source={project.mounts[0].source}" in operations[1]
    assert f"path={project.mounts[0].target}" in operations[1]


def test_sync_mounts_replaces_a_device_whose_definition_changed(tmp_path: Path) -> None:
    project = config(tmp_path)
    readonly_now = {**workspace_device(project), "readonly": "true"}
    runner = FakeRunner(
        [instance_with_devices(project.instance_name, {"workspace-0": readonly_now})]
    )

    attached, removed = Incus(runner).sync_mounts(project)

    assert attached == (project.mounts[0].target,)
    assert removed == ()
    operations = [command[4:7] for command, _ in runner.commands[1:]]
    assert operations == [
        ["config", "device", "remove"],
        ["config", "device", "add"],
    ]


def test_sync_mounts_surfaces_a_failed_device_change_with_a_remedy(tmp_path: Path) -> None:
    project = config(tmp_path)
    runner = FakeRunner(
        [
            instance_with_devices(project.instance_name, {}),
            Result("", "Error: device busy", 1),
        ]
    )

    try:
        Incus(runner).sync_mounts(project)
    except SandboxshError as exc:
        assert "device busy" in str(exc)
        assert "sandboxsh down" in str(exc)
    else:
        raise AssertionError("failed device change was silently ignored")


def legacy_rows(project) -> list[tuple[str, str, bool]]:
    return [(str(mount.source), mount.target, mount.readonly) for mount in project.mounts]


def test_assert_immutable_config_upgrades_a_legacy_fingerprint_in_place(tmp_path: Path) -> None:
    project = config(tmp_path)
    stamped = project.legacy_immutable_fingerprint(legacy_rows(project))
    runner = FakeRunner(
        [
            Result(f"{stamped}\n", "", 0),
            instance_with_devices(
                project.instance_name, {"workspace-0": workspace_device(project)}
            ),
        ]
    )

    Incus(runner).assert_immutable_config(project)

    update = runner.commands[2][0]
    assert update[4:7] == ["config", "set", project.instance_name]
    assert update[7] == f"user.sandboxsh.immutable={project.immutable_fingerprint}"


def test_legacy_upgrade_survives_mounts_changed_before_the_update(tmp_path: Path) -> None:
    # The stamp froze the OLD mount list; the config has since grown a mount.
    # The VM's devices still describe the old list, so the upgrade must match.
    project = config(tmp_path)
    old_rows = legacy_rows(project) + [("/somewhere/else", "/gone", True)]
    stamped = project.legacy_immutable_fingerprint(old_rows)
    devices = {
        "workspace-0": workspace_device(project),
        "workspace-1": {
            "type": "disk",
            "source": "/somewhere/else",
            "path": "/gone",
            "readonly": "true",
        },
    }
    runner = FakeRunner(
        [
            Result(f"{stamped}\n", "", 0),
            instance_with_devices(project.instance_name, devices),
        ]
    )

    Incus(runner).assert_immutable_config(project)

    update = runner.commands[2][0]
    assert update[7] == f"user.sandboxsh.immutable={project.immutable_fingerprint}"


def test_assert_immutable_config_still_rejects_changed_resources(tmp_path: Path) -> None:
    project = config(tmp_path)
    runner = FakeRunner(
        [
            Result("something-else\n", "", 0),
            instance_with_devices(project.instance_name, {}),
        ]
    )

    try:
        Incus(runner).assert_immutable_config(project)
    except SandboxshError as exc:
        assert "recreate" in str(exc)
    else:
        raise AssertionError("a changed immutable fingerprint was accepted")


def test_host_skill_sources_collects_each_existing_agent_directory(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    for relative in (".agents/skills", ".claude/skills", ".vibe/skills"):
        (tmp_path / relative).mkdir(parents=True)

    assert host_skill_sources() == (
        ("agents", (tmp_path / ".agents/skills").resolve()),
        ("claude", (tmp_path / ".claude/skills").resolve()),
        ("vibe", (tmp_path / ".vibe/skills").resolve()),
    )


def test_host_skill_sources_follows_claude_config_dir(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    skills = tmp_path / "claude-config" / "skills"
    skills.mkdir(parents=True)

    assert host_skill_sources() == (("claude", skills.resolve()),)


def test_host_instruction_source_shares_the_directory_holding_agents_md(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    agents = tmp_path / ".agents"
    agents.mkdir()
    (agents / "AGENTS.md").write_text("# rules\n")

    assert host_instruction_source() == agents.resolve()


def test_host_instruction_source_is_absent_without_a_host_agents_md(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".agents" / "skills").mkdir(parents=True)

    assert host_instruction_source() is None


def test_host_skill_sources_is_empty_without_skill_directories(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)

    assert host_skill_sources() == ()
