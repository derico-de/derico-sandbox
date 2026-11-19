import os
import subprocess
import sys
from pathlib import Path

import pytest

INSTALLER = Path(__file__).parents[1] / "install.sh"


@pytest.fixture
def installer(tmp_path):
    """Run the real installer with privileged operations and pipx stubbed out."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "commands.log"
    stub = bin_dir / "stub"
    stub.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "from pathlib import Path\n"
        "command = Path(sys.argv[0]).name\n"
        "args = sys.argv[1:]\n"
        "with open(os.environ['INSTALL_TEST_LOG'], 'a') as log:\n"
        "    log.write(' '.join([command, *args]) + '\\n')\n"
        "if command == 'sudo':\n"
        "    if args == ['-v'] and os.environ.get('INSTALL_TEST_SUDO_FAIL'):\n"
        "        sys.exit(1)\n"
        "    if args and args[0] == 'tee':\n"
        "        sys.stdin.read()\n"
        "elif command == 'incus' and args == ['--version']:\n"
        "    print(os.environ.get('INSTALL_TEST_INCUS', '6.22.0'))\n"
        "elif command == 'id':\n"
        "    print('1000' if args == ['-u'] else 'developer incus')\n"
        "elif command == 'pipx':\n"
        "    target = Path(os.environ['PIPX_BIN_DIR']) / 'sandboxsh'\n"
        "    target.write_text('#!/bin/sh\\nexit 0\\n')\n"
        "    target.chmod(0o755)\n"
    )
    stub.chmod(0o755)
    for command in ('sudo', 'incus', 'pipx', 'git', 'id', 'getent', 'modprobe'):
        (bin_dir / command).symlink_to(stub)

    def run(*arguments, incus="6.22.0", sudo_fail=False, sbin_only=False):
        if sbin_only:
            (bin_dir / "modprobe").unlink()
        env = os.environ.copy()
        env.update(
            PATH=f"{bin_dir}:/usr/bin:/bin",
            PIPX_BIN_DIR=str(bin_dir),
            INSTALL_TEST_LOG=str(log),
            INSTALL_TEST_INCUS=incus,
            INSTALL_TEST_SUDO_FAIL="1" if sudo_fail else "",
        )
        env.pop("SANDBOXSH_INSTALL_SOURCE", None)
        # Only virtualize the KVM device check; never run real sudo or pipx.
        script = """
function [() {
    if [[ $# == 2 && $1 == -e && $2 == /dev/kvm ]]; then
        return 0
    fi
    builtin [ "$@"
}
installer_path="$1"
shift
source "$installer_path" "$@"
"""
        result = subprocess.run(
            ["/bin/bash", "-c", script, "install-test", str(INSTALLER), *arguments],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return result, log.read_text() if log.exists() else ""

    return run


def test_installer_completes_with_mocked_host(installer):
    result, commands = installer()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "sudo apt-get update\n" in commands
    assert f"pipx install --force {INSTALLER.parent}\n" in commands


@pytest.mark.parametrize("arguments", [(), ("--no-deps",)])
def test_installer_explains_sudo_authentication_failure_before_changes(installer, arguments):
    result, commands = installer(*arguments, sudo_fail=True)
    assert result.returncode == 1
    assert "interactive terminal" in result.stderr
    assert "sudo -v\n" in commands
    assert "sudo tee" not in commands
    assert "sudo modprobe" not in commands
    assert "apt-get" not in commands
    assert "pipx" not in commands


def test_installer_finds_modprobe_outside_user_path(installer):
    candidates = [Path("/usr/sbin/modprobe"), Path("/sbin/modprobe")]
    modprobe = next((path for path in candidates if os.access(path, os.X_OK)), None)
    if modprobe is None:
        pytest.skip("host has no modprobe in the standard sbin directories")
    result, commands = installer("--no-deps", sbin_only=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"sudo {modprobe} br_netfilter\n" in commands
    assert "apt-get" not in commands


@pytest.mark.parametrize("version", ["6.0.4", "6.0.5", "6.21.0"])
def test_installer_rejects_incus_with_broken_acl_lookup(installer, version):
    result, commands = installer("--no-deps", incus=version)
    assert result.returncode == 1
    assert f"Incus {version} cannot enforce per-VM network ACLs" in result.stderr
    assert "sudo" not in commands
    assert "pipx" not in commands


@pytest.mark.parametrize("version", ["6.0.6", "6.22.0", "7.0.0"])
def test_installer_accepts_fixed_incus_versions(installer, version):
    result, commands = installer("--no-deps", incus=version)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "apt-get" not in commands
    assert f"pipx install --force {INSTALLER.parent}\n" in commands
