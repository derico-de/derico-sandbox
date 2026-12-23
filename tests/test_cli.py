import json
import os
from pathlib import Path

import pytest
from click.testing import CliRunner

from sandboxsh.cli import cli
from sandboxsh.config import load_config
from sandboxsh.incus import PNPM_STORE_DIR, Incus
from sandboxsh.process import Result


def test_init_writes_secure_defaults(tmp_path: Path) -> None:
    runner = CliRunner()
    with runner.isolated_filesystem(temp_dir=tmp_path):
        result = runner.invoke(cli, ["init", "--name", "My App", "--no-up"])
        assert result.exit_code == 0, result.output
        data = json.loads(Path(".sandboxsh.json").read_text())

    assert data["name"] == "my-app"
    assert data["dirs"] == ["."]
    assert data["firewall"] == {"enabled": True, "allow": []}
    assert data["agent_credentials"] is True
    assert data["resources"]["disk"] == "40GiB"


def test_help_exposes_expected_lifecycle() -> None:
    result = CliRunner().invoke(cli, ["--help"])
    assert result.exit_code == 0
    for command in (
        "init",
        "up",
        "down",
        "recreate",
        "destroy",
        "exec",
        "agent",
        "image",
        "update",
        "secret",
        "credentials",
    ):
        assert command in result.output


def test_doctor_requires_bridge_netfilter(monkeypatch) -> None:
    original_exists = Path.exists

    def exists(path: Path) -> bool:
        if path == Path("/dev/kvm"):
            return True
        if path == Path("/sys/module/br_netfilter"):
            return False
        return original_exists(path)

    monkeypatch.setattr(Path, "exists", exists)
    monkeypatch.setattr("sandboxsh.cli.shutil.which", lambda command: f"/usr/bin/{command}")
    monkeypatch.setattr(Incus, "verify_host_access", lambda self: self.project)
    monkeypatch.setattr(Incus, "default_network", lambda self: "incusbr-1000")
    monkeypatch.setattr(Incus, "blocked_forwarding_remedy", lambda self, network: None)
    monkeypatch.setattr(Incus, "list_instances", lambda self, prefix: [])

    result = CliRunner().invoke(cli, ["doctor"])

    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert result.exit_code == 1
    assert "FAIL br_netfilter kernel module is not loaded" in result.output
    assert "PASS host forwards traffic from bridge incusbr-1000" in result.output


def test_doctor_reports_a_container_runtime_blocking_the_bridge(monkeypatch) -> None:
    monkeypatch.setattr(Path, "exists", lambda path: True)
    monkeypatch.setattr("sandboxsh.cli.shutil.which", lambda command: f"/usr/bin/{command}")
    monkeypatch.setattr(Incus, "verify_host_access", lambda self: self.project)
    monkeypatch.setattr(Incus, "default_network", lambda self: "incusbr-1000")
    monkeypatch.setattr(
        Incus,
        "blocked_forwarding_remedy",
        lambda self, network: f"FORWARD policy is DROP and nothing accepts {network}",
    )
    monkeypatch.setattr(Incus, "list_instances", lambda self, prefix: [])

    result = CliRunner().invoke(cli, ["doctor"])

    assert result.exit_code == 1
    assert "FAIL FORWARD policy is DROP and nothing accepts incusbr-1000" in result.output


@pytest.mark.parametrize(
    ("arguments", "source_override", "expected_source"),
    (
        (
            ["update"],
            None,
            "git+https://github.com/derico-de/derico-sandbox.git@main",
        ),
        (
            ["update", "--ref", "v1.2.3"],
            "git+https://example.invalid/fork.git@old",
            "git+https://github.com/derico-de/derico-sandbox.git@v1.2.3",
        ),
    ),
)
def test_update_reinstalls_requested_github_revision(
    monkeypatch, arguments: list[str], source_override: str | None, expected_source: str
) -> None:
    class FakeRunner:
        def __init__(self) -> None:
            self.commands = []

        def run(self, command, **kwargs):
            self.commands.append((list(command), kwargs))
            return Result("", "", 0)

    runner = FakeRunner()
    monkeypatch.setattr("sandboxsh.cli.Runner", lambda: runner)
    monkeypatch.setattr("sandboxsh.cli.shutil.which", lambda command: f"/usr/bin/{command}")
    if source_override is None:
        monkeypatch.delenv("SANDBOXSH_INSTALL_SOURCE", raising=False)
    else:
        monkeypatch.setenv("SANDBOXSH_INSTALL_SOURCE", source_override)

    result = CliRunner().invoke(cli, arguments)

    assert result.exit_code == 0, result.output
    assert runner.commands == [
        (
            [
                "pipx",
                "install",
                "--force",
                expected_source,
            ],
            {"capture": False},
        )
    ]
    assert "Updated sandboxsh from" in result.output


@pytest.mark.parametrize("arguments", (["shell"], ["exec", "--", "true"]))
@pytest.mark.parametrize("ready", (True, False))
def test_shell_and_exec_wait_for_agent_before_entering(
    tmp_path: Path, monkeypatch, arguments: list[str], ready: bool
) -> None:
    from sandboxsh.errors import SandboxshError

    path = tmp_path / ".sandboxsh.json"
    path.write_text(json.dumps({"name": "demo", "dirs": ["."]}))
    calls = []

    class EntryRunner:
        def exec(self, command, **kwargs):
            calls.append("exec")

    def wait(self, instance):
        calls.append("wait")
        if not ready:
            raise SandboxshError("timed out waiting for the Incus agent")

    monkeypatch.setattr("sandboxsh.cli.Runner", EntryRunner)
    monkeypatch.setattr(Incus, "verify_host_access", lambda self: self.project)
    monkeypatch.setattr(Incus, "instance_status", lambda self, instance: "Running")
    monkeypatch.setattr(Incus, "wait_for_agent", wait)
    monkeypatch.setattr(Incus, "sync_comment_check", lambda *args: calls.append("hook"))

    result = CliRunner().invoke(cli, ["--config", str(path), *arguments])

    assert result.exit_code == (0 if ready else 1), result.output
    assert calls == (["wait", "hook", "exec"] if ready else ["wait"])
    if not ready:
        assert "timed out waiting for the Incus agent" in result.output


@pytest.mark.parametrize("arguments", (["up", "--no-shell"], ["shell"], ["exec", "--", "true"]))
def test_unresponsive_daemon_fails_during_bounded_preflight(
    tmp_path: Path, monkeypatch, arguments: list[str]
) -> None:
    from sandboxsh.errors import CommandTimeoutError

    path = tmp_path / ".sandboxsh.json"
    path.write_text(json.dumps({"name": "demo", "dirs": ["."]}))
    calls = []

    class UnresponsiveRunner:
        def run(self, command, **kwargs):
            calls.append((list(command), kwargs))
            assert kwargs["timeout"] == 30
            raise CommandTimeoutError(list(command), kwargs["timeout"])

    monkeypatch.setattr("sandboxsh.cli.Runner", UnresponsiveRunner)
    monkeypatch.setattr("sandboxsh.incus.grp.getgrnam", lambda name: None)

    result = CliRunner().invoke(cli, ["--config", str(path), *arguments])

    assert result.exit_code == 1, result.output
    assert "command timed out after 30s: incus" in result.output
    assert len(calls) == 1
    assert calls[0][0][4:] == ["project", "list", "--format=json"]


def test_up_waits_for_recovering_agent_before_pinning_allowlist(
    tmp_path: Path, monkeypatch
) -> None:
    from sandboxsh.security import AclPolicy

    path = tmp_path / ".sandboxsh.json"
    path.write_text(json.dumps({"name": "demo", "dirs": ["."]}))
    project = load_config(path)
    commands = []
    probes = 0

    class ResumeRunner:
        def run(self, command, **kwargs):
            nonlocal probes
            operation = list(command)[4:]
            commands.append(operation)
            if operation[0] == "list":
                return Result(
                    json.dumps([{"name": project.instance_name, "status": "Running"}]), "", 0
                )
            if operation == ["exec", project.instance_name, "--", "true"]:
                probes += 1
                if probes == 1:
                    return Result("", "Error: VM agent isn't currently running", 1)
                return Result("", "", 0)
            assert probes == 2, "allowlist written before the agent recovered"
            return Result("", "", 0)

    monkeypatch.setattr("sandboxsh.cli.Runner", ResumeRunner)
    monkeypatch.setattr("sandboxsh.cli._verify_and_approve", lambda *args: None)
    monkeypatch.setattr("sandboxsh.cli._prime_sudo", lambda *args: None)
    monkeypatch.setattr("sandboxsh.cli._publish_and_report", lambda *args: None)
    monkeypatch.setattr(Incus, "exists", lambda *args: True)
    monkeypatch.setattr(Incus, "assert_immutable_config", lambda *args: None)
    monkeypatch.setattr(Incus, "sync_mounts", lambda *args: ((), ()))
    monkeypatch.setattr(Incus, "apply_acl", lambda *args: AclPolicy({}, {}, ()))
    monkeypatch.setattr(Incus, "attach_acl", lambda *args: None)
    monkeypatch.setattr("sandboxsh.incus.time.sleep", lambda seconds: None)

    result = CliRunner().invoke(cli, ["--config", str(path), "up", "--no-shell"])

    assert result.exit_code == 0, result.output
    assert "Waiting for the Incus agent" in result.output
    assert len(commands) == 8
    assert commands[-3] == ["exec", project.instance_name, "--", "test", "-x",
                            "/usr/local/sbin/sandboxsh-agent-init"]
    assert commands[-2] == ["exec", project.instance_name, "--",
                            "/usr/local/sbin/sandboxsh-agent-init"]
    assert "inline-comments-init.sh" in commands[-1]
    assert not any(command[0] in ("start", "stop", "delete") for command in commands)


@pytest.mark.parametrize("scenario", ("loaded", "bad archive", "missing", "cancelled", "plain"))
def test_recreate_can_seed_docker_without_guest_network(
    tmp_path: Path, monkeypatch, scenario: str
) -> None:
    from sandboxsh.errors import CommandError
    from sandboxsh.security import AclPolicy

    path = tmp_path / ".sandboxsh.json"
    path.write_text(json.dumps({"name": "demo", "dirs": ["."]}))
    project = load_config(path)
    archive = tmp_path / "docker images.tar"
    payload = b"docker archive bytes\x00\xff"
    if scenario != "missing":
        archive.write_bytes(payload)
    events = []

    class ArchiveRunner:
        def run(self, command, **kwargs):
            assert list(command) == [
                "incus", "--force-local", "--project", f"user-{os.getuid()}",
                "exec", project.instance_name, "--mode=non-interactive", "--",
                "docker", "image", "load",
            ]
            assert kwargs["stdin"].read() == payload
            events.append("load")
            if scenario == "bad archive":
                raise CommandError(list(command), 1, "invalid image archive")
            return Result("Loaded image: demo:web\n", "", 0)

    def create(self, config):
        events.append("create with firewall")
        return AclPolicy({"egress": []}, {}, ())

    monkeypatch.setattr("sandboxsh.cli.Runner", ArchiveRunner)
    monkeypatch.setattr("sandboxsh.cli._verify_and_approve", lambda *args: None)
    monkeypatch.setattr("sandboxsh.cli._prime_sudo", lambda *args: None)
    monkeypatch.setattr("sandboxsh.cli._publish_and_report", lambda *args: events.append("publish"))
    monkeypatch.setattr(Incus, "exists", lambda *args: "destroy" not in events)
    monkeypatch.setattr(Incus, "destroy", lambda *args: events.append("destroy"))
    monkeypatch.setattr(Incus, "create_instance", create)
    monkeypatch.setattr(Incus, "sync_comment_check", lambda *args: events.append("hook"))
    monkeypatch.setattr(Incus, "configure_remote_pi", lambda *args: None)

    args = ["--config", str(path), "recreate", "--no-shell"]
    if scenario != "cancelled":
        args.append("--yes")
    if scenario != "plain":
        args.extend(("--docker-archive", str(archive)))
    result = CliRunner().invoke(cli, args, input="n\n" if scenario == "cancelled" else None)

    if scenario == "missing":
        assert result.exit_code == 2, result.output
        assert "does not exist" in result.output
        assert events == []
    elif scenario == "cancelled":
        assert result.exit_code == 1, result.output
        assert "recreate cancelled" in result.output
        assert events == []
    elif scenario == "bad archive":
        assert result.exit_code == 1, result.output
        assert "invalid image archive" in result.output
        assert events == ["destroy", "create with firewall", "load"]
    else:
        assert result.exit_code == 0, result.output
        expected = ["destroy", "create with firewall"]
        if scenario == "loaded":
            assert "Loaded image: demo:web" in result.output
            expected.append("load")
        assert events == [*expected, "hook", "publish"]


def test_guest_shell_keeps_pnpm_store_off_host_mount(tmp_path: Path) -> None:
    path = tmp_path / ".sandboxsh.json"
    path.write_text(json.dumps({"name": "demo", "dirs": ["."]}))
    config = load_config(path)

    argv = Incus().shell_argv(config)

    assert f"PNPM_CONFIG_STORE_DIR={PNPM_STORE_DIR}" in argv


@pytest.mark.parametrize("agent", ("claude", "pi"))
def test_guest_agent_exec_sets_the_host_visible_herdr_hint(monkeypatch, agent: str) -> None:
    monkeypatch.setenv("HERDR_AGENT", "stale-global-value")
    incus = Incus()

    environment = incus.exec_environment((agent,))

    assert environment["HERDR_AGENT"] == agent


def test_ordinary_guest_exec_clears_a_stale_herdr_hint(monkeypatch) -> None:
    monkeypatch.setenv("HERDR_AGENT", "pi")
    incus = Incus()

    environment = incus.exec_environment(("docker", "compose", "ps"))

    assert "HERDR_AGENT" not in environment


def test_guest_exec_uses_dev_identity_and_configured_workdir(tmp_path: Path) -> None:
    path = tmp_path / ".sandboxsh.json"
    path.write_text(
        json.dumps(
            {
                "name": "demo",
                "dirs": ["."],
                "workdir": "/workspaces/custom",
            }
        )
    )
    config = load_config(path)

    argv = Incus().exec_argv(config, ("docker", "compose", "ps"))

    assert argv[:6] == [
        "incus",
        "--force-local",
        "--project",
        f"user-{os.getuid()}",
        "exec",
        config.instance_name,
    ]
    assert "runuser" in argv
    assert "dev" in argv
    assert f"PNPM_CONFIG_STORE_DIR={PNPM_STORE_DIR}" in argv
    assert argv[-4:] == ["/workspaces/custom", "docker", "compose", "ps"]


class RecordingRunner:
    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    def run(self, command, **kwargs):
        self.commands.append([str(part) for part in command])
        return Result("", "", 0)

    def exec(self, command, **kwargs):  # pragma: no cover - not expected in these tests
        raise AssertionError("unexpected exec")


def publishing_project(tmp_path: Path, monkeypatch, **updates) -> Path:
    from sandboxsh import publish, security
    from sandboxsh.incus import Incus as RealIncus

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "state"))
    data = {
        "name": "demo",
        "dirs": ["."],
        "ports": [8080, {"guest": 8085, "host": 18085}],
        "tailscale": {"address": "100.64.0.1"},
    }
    data.update(updates)
    path = tmp_path / ".sandboxsh.json"
    path.write_text(json.dumps(data))

    monkeypatch.setattr(RealIncus, "verify_host_access", lambda self: self.project)
    monkeypatch.setattr(RealIncus, "instance_status", lambda self, instance: "Running")
    monkeypatch.setattr(RealIncus, "guest_ip", lambda self, config: "10.138.35.7")
    # No tailscale binary, so URLs fall back to the configured address.
    monkeypatch.setattr(publish.shutil, "which", lambda command: None)
    monkeypatch.setattr(security.click, "confirm", lambda *args, **kwargs: True)
    monkeypatch.setattr("sandboxsh.cli._interactive", lambda: True)
    return path


def test_publish_maps_approved_ports_onto_the_tailnet_address(tmp_path: Path, monkeypatch) -> None:
    from sandboxsh.publish import Publisher

    path = publishing_project(tmp_path, monkeypatch)
    runner = RecordingRunner()
    monkeypatch.setattr("sandboxsh.cli.Runner", lambda: runner)
    monkeypatch.setattr(Publisher, "helper_available", lambda self: True)

    result = CliRunner().invoke(cli, ["--config", str(path), "publish"])

    assert result.exit_code == 0, result.output
    sync = next(command for command in runner.commands if "sync" in command)
    assert sync[:3] == ["sudo", "/usr/local/sbin/sandboxsh-publish-port", "sync"]
    # listen address, then guest address, then <hostport>:<guestport>.
    assert sync[4:] == ["100.64.0.1", "10.138.35.7", "8080:8080", "18085:8085"]
    assert "http://100.64.0.1:8080 -> guest port 8080" in result.output
    assert "http://100.64.0.1:18085 -> guest port 8085" in result.output


def test_publishing_is_skipped_without_the_host_helper(tmp_path: Path, monkeypatch) -> None:
    from sandboxsh.publish import Publisher

    path = publishing_project(tmp_path, monkeypatch)
    runner = RecordingRunner()
    monkeypatch.setattr("sandboxsh.cli.Runner", lambda: runner)
    monkeypatch.setattr(Publisher, "helper_available", lambda self: False)

    result = CliRunner().invoke(cli, ["--config", str(path), "publish"])

    assert result.exit_code == 0, result.output
    assert not any("sandboxsh-publish-port" in " ".join(command) for command in runner.commands)
    assert "helper" in result.output
    assert "Nothing is published" in result.output


def test_url_prefers_the_published_port_over_the_vm_address(tmp_path: Path, monkeypatch) -> None:
    from sandboxsh.publish import Publisher

    path = publishing_project(tmp_path, monkeypatch)
    runner = RecordingRunner()
    monkeypatch.setattr("sandboxsh.cli.Runner", lambda: runner)
    monkeypatch.setattr(Publisher, "helper_available", lambda self: True)
    CliRunner().invoke(cli, ["--config", str(path), "publish"])

    published = CliRunner().invoke(cli, ["--config", str(path), "url", "8085"])
    assert published.output.strip() == "http://100.64.0.1:18085"

    direct = CliRunner().invoke(cli, ["--config", str(path), "url", "8085", "--vm"])
    assert direct.output.strip() == "http://10.138.35.7:8085"


def test_a_port_kept_off_the_tailnet_is_never_published(tmp_path: Path, monkeypatch) -> None:
    from sandboxsh.publish import Publisher

    path = publishing_project(tmp_path, monkeypatch, ports=[{"guest": 5432, "tailnet": False}])
    runner = RecordingRunner()
    monkeypatch.setattr("sandboxsh.cli.Runner", lambda: runner)
    monkeypatch.setattr(Publisher, "helper_available", lambda self: True)

    result = CliRunner().invoke(cli, ["--config", str(path), "publish"])

    assert result.exit_code == 0, result.output
    assert not any("sync" in command for command in runner.commands)
    assert "Nothing is published" in result.output


def host_with_sudo(monkeypatch) -> None:
    """Undo publishing_project's blanket `which` stub for sudo alone."""
    monkeypatch.setattr(
        "sandboxsh.cli.shutil.which",
        lambda command: "/usr/bin/sudo" if command == "sudo" else None,
    )


class SudoRunner(RecordingRunner):
    """A host whose sudo always asks for a password."""

    def run(self, command, **kwargs):
        self.commands.append([str(part) for part in command])
        if command[:2] == ["sudo", "-n"]:
            return Result("", "sudo: a password is required\n", 1)
        return Result("", "", 0)


def test_publish_asks_for_the_host_password_before_the_privileged_helper(
    tmp_path: Path, monkeypatch
) -> None:
    from sandboxsh.publish import Publisher

    path = publishing_project(tmp_path, monkeypatch)
    runner = SudoRunner()
    monkeypatch.setattr("sandboxsh.cli.Runner", lambda: runner)
    monkeypatch.setattr(Publisher, "helper_available", lambda self: True)
    host_with_sudo(monkeypatch)

    result = CliRunner().invoke(cli, ["--config", str(path), "publish"])

    assert result.exit_code == 0, result.output
    validate = runner.commands.index(["sudo", "-v"])
    helper = next(
        index
        for index, command in enumerate(runner.commands)
        if "sandboxsh-publish-port" in " ".join(command)
    )
    assert validate < helper
    assert "Host password required to publish ports" in result.output


def test_a_refused_host_password_fails_before_any_privileged_work(
    tmp_path: Path, monkeypatch
) -> None:
    from sandboxsh.publish import Publisher

    path = publishing_project(tmp_path, monkeypatch)

    class RefusingRunner(SudoRunner):
        def run(self, command, **kwargs):
            super().run(command, **kwargs)
            return Result("", "", 1)

    runner = RefusingRunner()
    monkeypatch.setattr("sandboxsh.cli.Runner", lambda: runner)
    monkeypatch.setattr(Publisher, "helper_available", lambda self: True)
    host_with_sudo(monkeypatch)

    result = CliRunner().invoke(cli, ["--config", str(path), "publish"])

    assert result.exit_code != 0
    assert "host sudo is required to publish ports" in result.output
    assert not any("sandboxsh-publish-port" in " ".join(command) for command in runner.commands)


def test_cached_sudo_credentials_are_never_reprompted(tmp_path: Path, monkeypatch) -> None:
    from sandboxsh.publish import Publisher

    path = publishing_project(tmp_path, monkeypatch)
    runner = RecordingRunner()  # Every sudo probe succeeds, as with a warm timestamp.
    monkeypatch.setattr("sandboxsh.cli.Runner", lambda: runner)
    monkeypatch.setattr(Publisher, "helper_available", lambda self: True)
    host_with_sudo(monkeypatch)

    result = CliRunner().invoke(cli, ["--config", str(path), "publish"])

    assert result.exit_code == 0, result.output
    assert ["sudo", "-v"] not in runner.commands
    assert "Host password required" not in result.output


def test_doctor_reports_a_legacy_image_builder(monkeypatch) -> None:
    monkeypatch.setattr(Path, "exists", lambda path: True)
    monkeypatch.setattr("sandboxsh.cli.shutil.which", lambda command: f"/usr/bin/{command}")
    monkeypatch.setattr(Incus, "verify_host_access", lambda self: self.project)
    monkeypatch.setattr(Incus, "default_network", lambda self: "incusbr-1000")
    monkeypatch.setattr(Incus, "blocked_forwarding_remedy", lambda self, network: None)
    monkeypatch.setattr(
        Incus,
        "list_instances",
        lambda self, prefix: (
            [{"name": f"{prefix}1000"}] if prefix.startswith("sandboxsh-image-builder") else []
        ),
    )

    result = CliRunner().invoke(cli, ["doctor"])

    assert "WARN legacy image builder sandboxsh-image-builder-1000" in result.output
    assert "delete sandboxsh-image-builder-1000 --force" in result.output


def test_help_exposes_the_image_cache_commands() -> None:
    result = CliRunner().invoke(cli, ["image", "--help"])
    assert result.exit_code == 0
    assert "cache" in result.output and "status" in result.output and "build" in result.output

    result = CliRunner().invoke(cli, ["image", "build", "--help"])
    for flag in (
        "--refresh",
        "--refresh-from",
        "--no-cache",
        "--no-publish",
        "--allow-stale",
        "--dry-run",
        "--generation",
    ):
        assert flag in result.output


class FakeReport:
    def __init__(self, *, dry_run=False, noop=False, published=True):
        self.policy = None
        self.dry_run = dry_run
        self.noop = noop
        self.published = published


def _builder_stub(monkeypatch, calls: list, report: FakeReport):
    class FakeBuilder:
        def __init__(self, incus, **kwargs):
            self.cache = type("Cache", (), {"legacy_builders": staticmethod(lambda: ())})()

        def build(self, alias, source, **options):
            calls.append((alias, source, options))
            if options.get("before_run") is not None:
                options["before_run"](None)
            return report

        def cache_rows(self, source):
            return list(self.rows)

        rows = [
            {
                "key": "a1b2c3d4a1b2c3d4",
                "stage": "10-base",
                "parent": "-",
                "age": "3d",
                "chain": "current",
                "build_allow": "-",
                "instance": "sandboxsh-cache-a1b2c3d4a1b2c3d4",
            }
        ]

        def prune(self, source, *, keep_generations, all_, wait):
            calls.append(("prune", source, keep_generations, all_, wait))
            return ("a1b2c3d4a1b2c3d4",)

    monkeypatch.setattr("sandboxsh.cli.ImageBuilder", FakeBuilder)
    monkeypatch.setattr(Incus, "verify_host_access", lambda self: self.project)


def test_image_build_passes_its_flags_and_primes_sudo_before_building(monkeypatch) -> None:
    calls: list = []
    _builder_stub(monkeypatch, calls, FakeReport(published=False))
    primed = []
    monkeypatch.setattr(
        "sandboxsh.cli._prime_sudo", lambda context, purpose: primed.append(purpose)
    )

    result = CliRunner().invoke(
        cli,
        [
            "image",
            "build",
            "--refresh-from",
            "50-agents",
            "--no-publish",
            "--allow-stale",
            "--no-wait",
        ],
    )

    assert result.exit_code == 0, result.output
    alias, source, options = calls[0]
    assert (alias, source) == ("sandboxsh/base", "images:debian/13/cloud")
    assert options["refresh_from"] == "50-agents"
    assert options["publish"] is False
    assert options["allow_stale"] is True
    assert options["wait"] is False
    assert options["dry_run"] is False
    assert primed == ["apply the image build's host-enforced firewall"]
    assert "without publishing" in result.output


def test_image_build_dry_run_and_noop_print_nothing_more(monkeypatch) -> None:
    calls: list = []
    _builder_stub(monkeypatch, calls, FakeReport(dry_run=True))

    result = CliRunner().invoke(cli, ["image", "build", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert calls[0][2]["dry_run"] is True
    assert "Published" not in result.output


def test_image_cache_list_renders_a_table(monkeypatch) -> None:
    _builder_stub(monkeypatch, [], FakeReport())

    result = CliRunner().invoke(cli, ["image", "cache", "list"])

    assert result.exit_code == 0, result.output
    header, row = result.output.splitlines()[:2]
    assert header.split() == ["KEY", "STAGE", "PARENT", "AGE", "CHAIN", "BUILD-ALLOW", "INSTANCE"]
    assert row.split() == [
        "a1b2c3d4a1b2c3d4",
        "10-base",
        "-",
        "3d",
        "current",
        "-",
        "sandboxsh-cache-a1b2c3d4a1b2c3d4",
    ]


def test_image_cache_prune_reports_removed_entries(monkeypatch) -> None:
    calls: list = []
    _builder_stub(monkeypatch, calls, FakeReport())

    result = CliRunner().invoke(cli, ["image", "cache", "prune", "--keep-generations", "2"])

    assert result.exit_code == 0, result.output
    assert calls == [("prune", "images:debian/13/cloud", 2, False, True)]
    assert "removed  a1b2c3d4a1b2c3d4" in result.output
    assert "Pruned 1 cache entry." in result.output


def test_image_cache_list_with_an_empty_cache_prints_the_header_only(monkeypatch) -> None:
    _builder_stub(monkeypatch, [], FakeReport())
    monkeypatch.setattr("sandboxsh.cli.ImageBuilder.rows", [])

    result = CliRunner().invoke(cli, ["image", "cache", "list"])

    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[0].split()[0] == "KEY"
    assert "(no cache entries)" in result.output
