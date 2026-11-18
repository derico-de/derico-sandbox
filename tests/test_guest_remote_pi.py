import json
import subprocess
from pathlib import Path

import pytest

SOURCE = Path(__file__).parents[1] / "guest" / "remote-pi-init.sh"


def run_init(tmp_path, local, remote, config, *, mounted=False):
    function = SOURCE.read_text().split("\n# Entrypoint", 1)[0]
    script = tmp_path / "init.sh"
    script.write_text(
        function + "\n"
        'install() { if [ "$1" = "-d" ]; then mkdir -p "${@: -2}"; '
        'else while [ $# -gt 2 ]; do shift; done; cp "$1" "$2"; fi; }\n'
        "chown() { :; }\n"
        f"mountpoint() {{ {'true' if mounted else 'false'}; }}\n"
        f'findmnt() {{ printf "%s\\n" "{local}"; }}\n'
        # A symlink stands in for a VM-namespace bind mount in this unprivileged test.
        'mount() { mv "$3" "$3.shared"; ln -s "$2" "$3"; }\n'
        f'configure_remote_pi_state "{local}" "{remote}" "{config}"\n'
    )
    return subprocess.run(["bash", str(script)], capture_output=True, text=True, check=True)


def test_boot_service_is_installed_once_even_without_a_gateway(tmp_path):
    unit = tmp_path / "remote-pi.service"
    log = tmp_path / "systemctl.log"
    script = tmp_path / "service-init.sh"
    script.write_text(
        SOURCE.read_text().split("\n# Entrypoint", 1)[0]
        + '\ninstall() { while [ $# -gt 2 ]; do shift; done; cp "$1" "$2"; }\n'
        + f'systemctl() {{ printf "%s\\n" "$*" >> "{log}"; }}\n'
        + f'configure_remote_pi_service "{unit}"\n'
        + f'configure_remote_pi_service "{unit}"\n'
    )

    subprocess.run(["bash", str(script)], check=True)

    assert "RequiresMountsFor=/home/dev/.pi" in unit.read_text()
    assert "ExecStart=/usr/local/sbin/sandboxsh-remote-pi-init" in unit.read_text()
    assert log.read_text().splitlines() == [
        "daemon-reload",
        "enable sandboxsh-remote-pi.service",
        "enable sandboxsh-remote-pi.service",
    ]
    finalize = SOURCE.parent / "stages" / "90-finalize.sh"
    assert "/usr/local/sbin/sandboxsh-remote-pi-init --install-service" in finalize.read_text()


def test_vm_state_does_not_copy_shared_pairing_or_sockets(tmp_path):
    remote = tmp_path / "shared" / "remote"
    remote.mkdir(parents=True)
    (remote / "identity.json").write_text("private identity")
    (remote / "peers.json").write_text("paired devices")
    (remote / "sessions").mkdir()
    (remote / "config.json").write_text('{"relay":"https://old.example","custom":true}')
    local = tmp_path / "local"
    config = tmp_path / "relay.json"
    config.write_text('{"relay":"http://10.138.35.1:3001"}')

    run_init(tmp_path, local, remote, config)

    assert remote.resolve() == local
    assert json.loads((local / "config.json").read_text()) == {
        "relay": "http://10.138.35.1:3001",
        "custom": True,
    }
    assert not (local / "identity.json").exists()
    assert not (local / "peers.json").exists()
    assert not (local / "sessions").exists()
    assert (remote.with_name("remote.shared") / "identity.json").read_text() == "private identity"


def test_repeated_init_preserves_vm_pairing_and_custom_configuration(tmp_path):
    local = tmp_path / "local"
    local.mkdir()
    (local / "identity.json").write_text("VM identity")
    (local / "config.json").write_text('{"relay":"http://old","custom":true}')
    remote = tmp_path / "remote"
    remote.symlink_to(local)
    config = tmp_path / "relay.json"
    config.write_text('{"relay":"http://10.138.35.1:3001"}')

    run_init(tmp_path, local, remote, config, mounted=True)
    run_init(tmp_path, local, remote, config, mounted=True)

    assert (local / "identity.json").read_text() == "VM identity"
    assert json.loads((local / "config.json").read_text())["custom"] is True


def test_init_without_gateway_keeps_a_vm_local_custom_relay(tmp_path):
    local = tmp_path / "local"
    local.mkdir()
    (local / "config.json").write_text('{"relay":"https://own.example"}')
    remote = tmp_path / "remote"
    remote.symlink_to(local)

    run_init(tmp_path, local, remote, tmp_path / "missing.json", mounted=True)

    assert json.loads((local / "config.json").read_text())["relay"] == "https://own.example"


def test_init_refuses_to_replace_an_unrelated_existing_mount(tmp_path):
    local = tmp_path / "local"
    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / "identity.json").write_text("unrelated identity")

    with pytest.raises(subprocess.CalledProcessError) as failure:
        run_init(tmp_path, local, remote, tmp_path / "missing.json", mounted=True)

    assert "foreign remote-pi mount" in failure.value.stderr
    assert (remote / "identity.json").read_text() == "unrelated identity"


def test_invalid_gateway_config_does_not_replace_existing_config(tmp_path):
    local = tmp_path / "local"
    local.mkdir()
    original = '{"relay":"https://own.example"}'
    (local / "config.json").write_text(original)
    remote = tmp_path / "remote"
    remote.symlink_to(local)
    config = tmp_path / "relay.json"
    config.write_text("not JSON")
    with pytest.raises(subprocess.CalledProcessError):
        run_init(tmp_path, local, remote, config, mounted=True)
    assert (local / "config.json").read_text() == original
