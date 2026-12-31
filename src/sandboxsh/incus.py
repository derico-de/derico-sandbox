from __future__ import annotations

import grp
import hashlib
import ipaddress
import json
import os
import shlex
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote, urlencode

import click

from .config import Mount, ProjectConfig, parse_size
from .errors import CommandTimeoutError, SandboxshError
from .process import Result, Runner
from .remote_pi import load_gateway
from .secrets import (
    GITLAB_CREDENTIAL_HELPER,
    GUEST_GLAB_AGENT,
    GUEST_SECRETS_DIR,
    GUEST_SECRETS_NOTE,
    get_secret,
    gitlab_token_name,
    guest_gitlab_credential_helper,
    guest_glab_agent_script,
    guest_secrets_note,
    require_secrets,
)
from .security import AclPolicy, build_acl_policy

DEFAULT_POOL = os.environ.get("SANDBOXSH_STORAGE_POOL", "default")
CREDS_VOLUME = "sandboxsh-agent-creds"
CONTROL_TIMEOUT = 30
GUEST_PROBE_TIMEOUT = 10

# Guest mount point for the host's user-level agent skills. The guest-side
# init links these into each agent's active configuration.
HOST_SKILLS_TARGET = "/opt/sandboxsh/host-skills"

# Guest mount point for the host's user-level agent instructions. The guest-side
# init links `AGENTS.md` from here into each agent's active configuration.
HOST_INSTRUCTIONS_TARGET = "/opt/sandboxsh/host-instructions"

# Older daemons validate a bridged NIC's `security.acls` against the network
# project (`default`, because the user project has features.networks=false) but
# look the same ACL up in the *instance* project while starting the NIC. The ACL
# API only ever writes to the network project, so no reachable configuration
# satisfies both and every start fails with "Network ACL not found". Upstream
# fixed the start-time lookup in 6.0.6 (LTS) and 6.22.0.
ACL_PROJECT_FIX_LTS = (6, 0, 6)
ACL_PROJECT_FIX_FEATURE = (6, 22, 0)

WORKSPACE_DEVICE_PREFIX = "workspace-"

# pnpm 11 keeps a SQLite index in its package store. Host project mounts use
# virtiofs/9p, whose locking/mmap semantics can make that index fail with
# SQLITE_IOERR, so keep the store on the VM's local filesystem.
PNPM_STORE_DIR = "/home/dev/.local/share/pnpm/store"
PNPM_STORE_ENV = f"PNPM_CONFIG_STORE_DIR={PNPM_STORE_DIR}"

# Herdr sees the host-side `incus exec` wrapper rather than processes inside the
# VM. Its documented wrapper hint lets it apply the right screen manifest to the
# terminal stream without exposing Herdr's host control socket to guest root.
HERDR_AGENT_COMMANDS = frozenset({"claude", "pi"})

PIN_BEGIN = "# BEGIN sandboxsh allowlist"
PIN_END = "# END sandboxsh allowlist"

# Interfaces the guest creates for its own containers. They carry a global IPv4
# that means nothing to the host, so they must never be taken for the VM address.
GUEST_LOCAL_INTERFACES = ("docker", "br-", "veth", "virbr", "cni", "flannel")

# Image property the builder stamps with the root-disk size of its template.
IMAGE_DISK_PROPERTY = "user.sandboxsh.disk"


@dataclass(frozen=True)
class ResolvedImage:
    fingerprint: str
    architecture: str
    serial: str = ""


def host_skill_sources() -> tuple[tuple[str, Path], ...]:
    """The host's user-level agent skill directories that exist.

    Skills are instructions, not credentials, so sharing them read-only does
    not widen the credential surface the way mounting all of ~/.claude or
    ~/.vibe would. `~/.agents/skills` is the cross-agent standard location.
    """
    claude_config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    candidates = (
        ("agents", Path.home() / ".agents" / "skills"),
        ("claude", claude_config / "skills"),
        ("vibe", Path.home() / ".vibe" / "skills"),
    )
    return tuple((name, path.resolve()) for name, path in candidates if path.is_dir())


def host_instruction_source() -> Path | None:
    """The host directory holding the user-level `AGENTS.md`, when it exists.

    `~/.agents/AGENTS.md` is the cross-agent standard; a host `CLAUDE.md` that
    only imports it needs no separate mount, and sharing all of ~/.claude to
    reach one file would widen the credential surface. The whole directory is
    shared because a VM disk device cannot bind a single file.
    """
    agents = Path.home() / ".agents"
    if not (agents / "AGENTS.md").is_file():
        return None
    return agents.resolve()


def parse_server_version(value: str) -> tuple[int, int, int] | None:
    parts = value.strip().split(".")[:3]
    numbers = []
    for part in parts:
        digits = ""
        for character in part:
            if not character.isdigit():
                break
            digits += character
        if not digits:
            break
        numbers.append(int(digits))
    if not numbers:
        return None
    while len(numbers) < 3:
        numbers.append(0)
    return (numbers[0], numbers[1], numbers[2])


def acl_project_lookup_is_broken(version: tuple[int, int, int]) -> bool:
    if version[0] != 6:
        return version[0] < 6
    if version[1] == 0:
        return version < ACL_PROJECT_FIX_LTS
    return version < ACL_PROJECT_FIX_FEATURE


class Incus:
    def __init__(self, runner: Runner | None = None) -> None:
        self.runner = runner or Runner()
        self.project = f"user-{os.getuid()}"
        cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        self.client_config = cache / "sandboxsh" / "incus-client"
        self.client_config.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.client_config.chmod(0o700)
        self.environment = dict(os.environ)
        # An isolated Incus client config has `local` as its default. It cannot be
        # redirected by a user's normal config.yml to an administrator TLS remote.
        self.environment["INCUS_CONF"] = str(self.client_config)
        self.environment["INCUS_REMOTE"] = "local"

    def command(
        self,
        *args: str,
        input_text: str | None = None,
        stdin: BinaryIO | None = None,
        check: bool = True,
        capture: bool = True,
        timeout: float | None = None,
    ) -> Result:
        # Never inherit a configured TLS/default remote or project. Force the
        # package-provided local user socket and the per-UID restricted project.
        return self.runner.run(
            ["incus", "--force-local", "--project", self.project, *args],
            input_text=input_text,
            stdin=stdin,
            check=check,
            capture=capture,
            env=self.environment,
            timeout=timeout,
        )

    def _host_acl_name(self, config: ProjectConfig) -> str:
        prefix = f"acl-u{os.getuid()}-"
        digest = hashlib.sha256(config.acl_name.encode()).hexdigest()[:8]
        stem_length = 63 - len(prefix) - len(digest) - 1
        return f"{prefix}{config.acl_name[:stem_length]}-{digest}"

    def _admin_command(
        self,
        *args: str,
        check: bool = True,
    ) -> Result:
        """Run a fixed ACL control-plane operation through trusted host sudo."""
        return self.runner.run(
            ["sudo", "incus", "--force-local", *args],
            check=check,
            timeout=CONTROL_TIMEOUT,
        )

    def _admin_acl_query(
        self,
        action: str,
        acl: str,
        *,
        data: dict | None = None,
        check: bool = True,
    ) -> Result:
        path = f"/1.0/network-acls/{quote(acl, safe='')}"
        endpoint = f"{path}?{urlencode({'project': 'default'})}"
        command = ["sudo", "incus", "--force-local", "query", "-X", action]
        if data is not None:
            command.extend(("-d", json.dumps(data)))
        command.append(endpoint)
        return self.runner.run(command, check=check, timeout=CONTROL_TIMEOUT)

    def server_version(self) -> tuple[int, int, int] | None:
        result = self.command("query", "/1.0", check=False, timeout=CONTROL_TIMEOUT)
        if result.returncode:
            return None
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            return None
        environment = payload.get("environment")
        if not isinstance(environment, dict):
            return None
        return parse_server_version(str(environment.get("server_version", "")))

    def verify_acl_enforcement(self) -> tuple[int, int, int] | None:
        """Reject daemons that cannot enforce a NIC ACL in the user project."""
        version = self.server_version()
        if version is None or not acl_project_lookup_is_broken(version):
            return version
        rendered = ".".join(str(part) for part in version)
        raise SandboxshError(
            f"Incus {rendered} cannot enforce per-VM network ACLs in the restricted "
            f"user project {self.project!r}: it starts bridged NICs by resolving "
            "`security.acls` in the instance project while ACLs only exist in the "
            "`default` network project, so every VM fails to start with "
            "'Network ACL not found'. Upgrade to Incus "
            f"{'.'.join(str(part) for part in ACL_PROJECT_FIX_LTS)} (LTS) or "
            f"{'.'.join(str(part) for part in ACL_PROJECT_FIX_FEATURE)}+."
        )

    def verify_host_access(self) -> str:
        """Require the restricted incus-user socket, never incus-admin by default."""
        try:
            admin = grp.getgrnam("incus-admin")
        except KeyError:
            admin = None
        is_admin = bool(
            admin and (admin.gr_gid in os.getgroups() or os.environ.get("USER") in admin.gr_mem)
        )
        if is_admin and os.environ.get("SANDBOXSH_ALLOW_ADMIN") != "1":
            raise SandboxshError(
                "current user has incus-admin access, which is host-root-equivalent. "
                "Use the restricted `incus` group/user socket, or set "
                "SANDBOXSH_ALLOW_ADMIN=1 after reviewing the risk."
            )

        expected = self.project
        result = self.command("project", "list", "--format=json", timeout=CONTROL_TIMEOUT)
        try:
            projects = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise SandboxshError("Incus returned invalid project data") from exc
        names = {project.get("name") for project in projects}
        admin_override = os.environ.get("SANDBOXSH_ALLOW_ADMIN") == "1"
        if expected not in names or (not admin_override and names != {expected}):
            raise SandboxshError(
                f"Incus access is not confined exclusively to restricted project {expected!r}. "
                "Ensure the user is in `incus` (not `incus-admin`), incus-user.socket is enabled, "
                "and the package-provided local user socket is active."
            )
        restricted = self.command(
            "project", "get", expected, "restricted", timeout=CONTROL_TIMEOUT
        ).stdout.strip()
        if restricted != "true":
            raise SandboxshError(f"Incus project {expected!r} is not restricted")
        network_feature = self.command(
            "project", "get", expected, "features.networks", timeout=CONTROL_TIMEOUT
        ).stdout.strip()
        if network_feature not in ("", "false"):
            raise SandboxshError(
                f"Incus project {expected!r} must use features.networks=false "
                "for its incus-user managed bridge"
            )
        # The ACL is the whole network boundary, so a daemon that silently cannot
        # apply it is a hard failure rather than a degraded mode.
        self.verify_acl_enforcement()
        return expected

    @staticmethod
    def _not_found(result: Result) -> bool:
        output = f"{result.stdout}\n{result.stderr}".lower()
        return "not found" in output or "doesn't exist" in output

    @staticmethod
    def _already_exists(result: Result) -> bool:
        output = f"{result.stdout}\n{result.stderr}".lower()
        return "already exists" in output

    @staticmethod
    def _probe_error(label: str, result: Result) -> SandboxshError:
        detail = result.stderr.strip() or result.stdout.strip() or "unknown Incus error"
        return SandboxshError(f"cannot query {label}: {detail}")

    def _instance_record(self, instance: str) -> dict | None:
        result = self.command(
            "list", instance, "--format=json", check=False, timeout=CONTROL_TIMEOUT
        )
        if result.returncode:
            raise self._probe_error(f"instance {instance}", result)
        try:
            entries = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise SandboxshError(f"Incus returned invalid state for {instance}") from exc
        return next((entry for entry in entries if entry.get("name") == instance), None)

    def exists(self, instance: str) -> bool:
        return self._instance_record(instance) is not None

    def image_exists(self, image: str) -> bool:
        result = self.command("image", "info", image, check=False)
        if result.returncode == 0:
            return True
        if self._not_found(result):
            return False
        raise self._probe_error(f"image {image}", result)

    def list_instances(self, prefix: str) -> list[dict]:
        """Instance records whose names start with `prefix`."""
        result = self.command("list", prefix, "--format=json", check=False)
        if result.returncode:
            raise self._probe_error(f"instances {prefix}*", result)
        try:
            records = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise SandboxshError("Incus returned invalid instance data") from exc
        return [
            record
            for record in records
            if isinstance(record, dict) and str(record.get("name", "")).startswith(prefix)
        ]

    def copy_instance(self, source: str, target: str) -> None:
        self.command("copy", source, target)

    def rename_instance(self, source: str, target: str) -> None:
        self.command("rename", source, target)

    def delete_instance(self, instance: str, *, check: bool = False) -> None:
        self.command("delete", instance, "--force", check=check)

    def set_config(self, instance: str, values: Mapping[str, str]) -> None:
        self.command(
            "config", "set", instance, *(f"{key}={value}" for key, value in values.items())
        )

    def image_property(self, image: str, key: str) -> str | None:
        """An image property, or None when the image or the property is absent."""
        result = self.command("image", "get-property", image, key, check=False)
        if result.returncode == 0:
            return result.stdout.strip()
        if self._not_found(result):
            return None
        raise self._probe_error(f"image {image} property {key}", result)

    def resolve_vm_image(self, source: str) -> ResolvedImage:
        """Pin an image alias to the VM-image fingerprint it names right now.

        The remote answers first; when it is unreachable, the copy Incus already
        caches for that alias is the best available pin.
        """
        result = self.command("image", "info", source, "--vm", check=False)
        if result.returncode == 0:
            fields = {}
            for line in result.stdout.splitlines():
                key, separator, value = line.partition(":")
                if separator and not line.startswith(" "):
                    fields[key.strip().lower()] = value.strip()
                elif separator and key.strip().lower() == "serial":
                    fields["serial"] = value.strip()
            fingerprint = fields.get("fingerprint", "")
            if fingerprint:
                return ResolvedImage(
                    fingerprint, fields.get("architecture", ""), fields.get("serial", "")
                )
        remote, separator, alias = source.partition(":")
        listing = self.command("image", "list", "--format=json", check=False)
        if listing.returncode == 0 and separator:
            try:
                images = json.loads(listing.stdout)
            except json.JSONDecodeError:
                images = []
            for image in images:
                update = image.get("update_source") or {}
                if image.get("type") == "virtual-machine" and update.get("alias") == alias:
                    return ResolvedImage(
                        str(image.get("fingerprint", "")),
                        str(image.get("architecture", "")),
                        str((image.get("properties") or {}).get("serial", "")),
                    )
        detail = result.stderr.strip() or result.stdout.strip() or "unknown Incus error"
        raise SandboxshError(
            f"cannot resolve source image {source!r} to a VM image: {detail}; the remote "
            "must be reachable once so the build can pin a fingerprint"
        )

    def publish(self, instance: str, alias: str, properties: Mapping[str, str]) -> None:
        self.command(
            "publish",
            instance,
            "--alias",
            alias,
            "--reuse",
            *(f"{key}={value}" for key, value in properties.items()),
        )

    def volume_exists(self, name: str, pool: str = DEFAULT_POOL) -> bool:
        result = self.command("storage", "volume", "show", pool, name, check=False)
        if result.returncode == 0:
            return True
        if self._not_found(result):
            return False
        raise self._probe_error(f"storage volume {pool}/{name}", result)

    def ensure_credentials_volume(self) -> None:
        if not self.volume_exists(CREDS_VOLUME):
            self.command("storage", "volume", "create", DEFAULT_POOL, CREDS_VOLUME)

    def assert_immutable_config(self, config: ProjectConfig) -> None:
        result = self.command(
            "config",
            "get",
            config.instance_name,
            "user.sandboxsh.immutable",
            check=False,
        )
        actual = result.stdout.strip() if result.returncode == 0 else ""
        if actual == config.immutable_fingerprint:
            return
        if actual and actual == self._legacy_fingerprint(config):
            # Stamped before mounts became mutable; upgrade in place so the VM
            # does not demand a recreate over a format change.
            self.command(
                "config",
                "set",
                config.instance_name,
                f"user.sandboxsh.immutable={config.immutable_fingerprint}",
            )
            return
        raise SandboxshError(
            "image, resource, or agent-credential settings changed; "
            "run `sandboxsh recreate` to apply immutable VM configuration"
        )

    def _legacy_fingerprint(self, config: ProjectConfig) -> str:
        """The mount-inclusive fingerprint this VM would have been stamped with.

        The mount rows come from the VM's own workspace devices, which are
        exactly what the retired format froze, so the upgrade succeeds even
        when .sandboxsh.json has changed its mounts since the stamp.
        """
        record = self._instance_record(config.instance_name)
        indexed = []
        for name, device in ((record or {}).get("devices") or {}).items():
            suffix = name.removeprefix(WORKSPACE_DEVICE_PREFIX)
            if name == suffix or not suffix.isdigit():
                continue
            indexed.append((int(suffix), device))
        mounts = [
            (device.get("source", ""), device.get("path", ""), device.get("readonly") == "true")
            for _, device in sorted(indexed)
        ]
        return config.legacy_immutable_fingerprint(mounts)

    @staticmethod
    def _mount_device(mount: Mount) -> dict[str, str]:
        device = {"type": "disk", "source": str(mount.source), "path": mount.target}
        if mount.readonly:
            device["readonly"] = "true"
        return device

    @staticmethod
    def _device_args(device: dict[str, str]) -> list[str]:
        return [f"{key}={value}" for key, value in device.items() if key != "type"]

    @staticmethod
    def _same_disk(current: dict, wanted: dict[str, str]) -> bool:
        return (
            current.get("source") == wanted["source"]
            and current.get("path") == wanted["path"]
            and (current.get("readonly") == "true") == (wanted.get("readonly") == "true")
        )

    def _device_command(self, instance: str, action: str, name: str, *args: str) -> None:
        result = self.command("config", "device", action, instance, name, *args, check=False)
        if result.returncode:
            detail = result.stderr.strip() or result.stdout.strip() or "unknown Incus error"
            raise SandboxshError(
                f"could not {action} device {name} on {instance}: {detail}; "
                "if the change cannot apply live, run `sandboxsh down` and retry"
            )

    def sync_mounts(self, config: ProjectConfig) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Bring workspace disk devices in line with the approved configuration.

        Mounts are not part of the immutable fingerprint: they hotplug into a
        running VM and apply at boot for a stopped one, so a changed directory
        list never costs the VM-local disk. The caller has already passed the
        host-approval gate that vetted these mounts.

        Returns the guest paths that were (re)attached and those removed.
        """
        record = self._instance_record(config.instance_name)
        if record is None:
            raise SandboxshError(f"instance disappeared: {config.instance_name}")
        existing = {
            name: device
            for name, device in (record.get("devices") or {}).items()
            if name.startswith(WORKSPACE_DEVICE_PREFIX)
        }
        desired = {
            f"{WORKSPACE_DEVICE_PREFIX}{index}": self._mount_device(mount)
            for index, mount in enumerate(config.mounts)
        }

        removed = []
        for name in sorted(set(existing) - set(desired)):
            self._device_command(config.instance_name, "remove", name)
            removed.append(existing[name].get("path", name))
        attached = []
        for name, device in desired.items():
            current = existing.get(name)
            if current is not None and self._same_disk(current, device):
                continue
            if current is not None:
                self._device_command(config.instance_name, "remove", name)
            self._device_command(
                config.instance_name, "add", name, "disk", *self._device_args(device)
            )
            attached.append(device["path"])
        return tuple(attached), tuple(removed)

    def instance_status(self, instance: str) -> str | None:
        record = self._instance_record(instance)
        return record.get("status") if record else None

    def _wait_for_guest_command(
        self, instance: str, *command: str, timeout: int, description: str
    ) -> None:
        deadline = time.monotonic() + timeout
        waiting = False
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                result = self.command(
                    "exec",
                    instance,
                    "--",
                    *command,
                    check=False,
                    timeout=min(GUEST_PROBE_TIMEOUT, remaining),
                )
                if result.returncode == 0:
                    return
            except CommandTimeoutError:
                pass
            if not waiting:
                click.echo(f"Waiting for {description}...", err=True)
                waiting = True
            time.sleep(min(2, max(0, deadline - time.monotonic())))
        raise SandboxshError(f"timed out waiting for {description}")

    def wait_for_agent(self, instance: str, timeout: int = 300) -> None:
        self._wait_for_guest_command(
            instance, "true", timeout=timeout, description=f"the Incus agent in {instance}"
        )

    def wait_for_mount(self, instance: str, path: str, timeout: int = 120) -> None:
        self._wait_for_guest_command(
            instance,
            "mountpoint",
            "-q",
            path,
            timeout=timeout,
            description=f"{path} to mount in {instance}",
        )

    def default_network(self) -> str:
        result = self.command("profile", "device", "get", "default", "eth0", "network", check=False)
        network = result.stdout.strip()
        if result.returncode or not network:
            raise SandboxshError("default Incus profile has no managed eth0 network")
        return network

    def blocked_forwarding_remedy(self, network: str) -> str | None:
        """Report a container runtime's FORWARD lockdown swallowing the bridge.

        The VM's traffic is routed off the bridge, so it crosses the host's IPv4
        FORWARD hook. Docker and podman set that policy to DROP and accept only
        their own bridges, which silently blackholes every allowlisted endpoint;
        host-side checks keep working because host traffic never passes FORWARD.
        """
        forward = self.runner.run(["sudo", "-n", "iptables", "-S", "FORWARD"], check=False)
        if forward.returncode:
            # No iptables, or no cached credentials to read it with.
            return None
        if not any(line.strip() == "-P FORWARD DROP" for line in forward.stdout.splitlines()):
            return None
        # Any chain will do -- ufw, firewalld, and a hand-written DOCKER-USER rule
        # all end up as an accept for the bridge somewhere in the filter table.
        existing = self.runner.run(["sudo", "-n", "iptables", "-S"], check=False)
        if existing.returncode == 0 and any(
            f"-i {network} " in f"{line} " and line.endswith("-j ACCEPT")
            for line in existing.stdout.splitlines()
        ):
            return None
        chain = "DOCKER-USER" if "-j DOCKER-USER" in forward.stdout else "FORWARD"
        return (
            f"the host's IPv4 FORWARD policy is DROP and nothing accepts bridge "
            f"{network!r}, so the VM cannot reach any allowlisted endpoint. A "
            "container runtime (Docker/podman) installs that policy. Allow the "
            "bridge, which leaves ACL enforcement in the bridge table untouched:\n"
            f"  sudo iptables -I {chain} -i {network} -j ACCEPT\n"
            f"  sudo iptables -I {chain} -o {network} -m conntrack "
            "--ctstate RELATED,ESTABLISHED -j ACCEPT\n"
            f"On a ufw-managed host, `sudo ufw route allow in on {network}` is "
            "equivalent and is recognised here too. Both are lost on reboot; "
            "re-run the installer with --forward-unit to add a systemd unit that "
            "reapplies the rule at every boot:\n"
            "  curl -fsSL https://raw.githubusercontent.com/derico-de/"
            "derico-sandbox/main/install.sh | bash -s -- --forward-unit --no-deps"
        )

    def bridge_gateway(self, network: str) -> str | None:
        value = self.command("network", "get", network, "ipv4.address", check=False)
        address = value.stdout.strip()
        if not value.returncode and address and address != "none":
            try:
                return str(ipaddress.ip_interface(address).ip)
            except ValueError:
                pass
        return self._bridge_gateway_from_kernel(network)

    def _bridge_gateway_from_kernel(self, network: str) -> str | None:
        """Read the bridge address the host itself holds.

        incus-user owns its per-uid bridge in the `default` network project, and
        a restricted project can see that the network exists without being able
        to read its configuration -- `network list` shows an empty IPv4 column
        and `network get ipv4.address` answers with nothing. The gateway is not
        actually absent in that case, so ask the kernel, which needs no Incus
        permission and cannot answer with an unresolved `auto`.
        """
        result = self.runner.run(
            ["ip", "-4", "-o", "addr", "show", "dev", network],
            check=False,
        )
        if result.returncode:
            return None
        fallback = None
        for line in result.stdout.splitlines():
            fields = line.split()
            if "inet" not in fields:
                continue
            candidate = fields[fields.index("inet") + 1 :]
            if not candidate:
                continue
            try:
                parsed = str(ipaddress.ip_interface(candidate[0]).ip)
            except ValueError:
                continue
            if "global" in fields:
                return parsed
            fallback = fallback or parsed
        return fallback

    def apply_acl(self, config: ProjectConfig) -> AclPolicy:
        network = self.default_network()
        gateway = self.bridge_gateway(network)
        if config.ports and gateway is None:
            raise SandboxshError(
                "cannot determine the Incus bridge gateway; refusing an unscoped ingress rule"
            )
        policy = build_acl_policy(config, bridge_gateway=gateway)
        # incus-user owns its bridge in the default network project, so its
        # restricted certificate can attach ACLs but cannot manage them. Keep
        # this privileged surface limited to fixed ACL CRUD operations.
        acl = self._host_acl_name(config)
        created = self._admin_command(
            "--project",
            "default",
            "network",
            "acl",
            "create",
            acl,
            check=False,
        )
        if created.returncode and not self._already_exists(created):
            raise self._probe_error(f"create network ACL {acl}", created)
        self._admin_acl_query("PUT", acl, data=policy.document)
        return policy

    def pin_allowlist(self, policy: AclPolicy, *, instance: str) -> None:
        """Point the guest at the exact addresses the host wrote into the ACL.

        The ACL is a snapshot of what the *host* resolved. A guest that resolves
        the same name itself gets a different subset from any rotating CDN, dials
        an address the ACL never allowed, and hangs until its connect timeout.
        This is availability, not enforcement: guest root can edit /etc/hosts, but
        the ACL still decides what may leave the NIC.
        """
        entries = []
        for host, addresses in sorted(policy.resolutions.items()):
            # Literal IP/CIDR endpoints are already what the guest dials.
            usable = [address for address in addresses if "/" not in address and address != host]
            # A name found in /etc/hosts answers both families from that entry, so
            # keeping IPv4 also stops the guest from stalling on CDN v6 edges when
            # the bridge has no working IPv6 egress.
            preferred = [address for address in usable if ":" not in address] or usable
            # Tailscale MagicDNS names are FQDNs like powerman.adal-gorgon.ts.net.
            # Pin the short name (powerman) as an alias too, so guest tools can
            # use the same short hostname they would use on the host.
            aliases = [host]
            if host.endswith(".ts.net"):
                short = host.split(".", 1)[0]
                if short and short != host:
                    aliases.append(short)
            for address in preferred:
                entries.append(f"{address} {' '.join(aliases)}")
        document = "\n".join([PIN_BEGIN, *entries, PIN_END]) + "\n"
        script = (
            f"set -e; sed -i '/{PIN_BEGIN}/,/{PIN_END}/d' /etc/hosts; "
            "printf '%s' \"$1\" >> /etc/hosts"
        )
        self.command(
            "exec",
            instance,
            "--",
            "bash",
            "-c",
            script,
            "sandboxsh",
            document,
            timeout=CONTROL_TIMEOUT,
        )

    def unpin_allowlist(self, instance: str) -> None:
        self.command(
            "exec",
            instance,
            "--",
            "sed",
            "-i",
            f"/{PIN_BEGIN}/,/{PIN_END}/d",
            "/etc/hosts",
        )

    def attach_acl(self, config: ProjectConfig, *, instance: str | None = None) -> None:
        target = instance or config.instance_name
        settings = {
            "security.acls": self._host_acl_name(config),
            "security.acls.default.ingress.action": "reject",
            "security.acls.default.egress.action": "reject",
            "security.acls.default.ingress.logged": "true",
            "security.acls.default.egress.logged": "true",
            "security.ipv4_filtering": "true",
            "security.ipv6_filtering": "true",
        }
        override = self.command(
            "config",
            "device",
            "override",
            target,
            "eth0",
            *(f"{key}={value}" for key, value in settings.items()),
            check=False,
        )
        if override.returncode == 0:
            return
        # The inherited device is already overridden on subsequent starts. Update
        # each property in place so `sandboxsh up` and firewall refresh are idempotent.
        for key, value in settings.items():
            self.command("config", "device", "set", target, "eth0", key, value)

    def detach_acl(self, instance: str) -> None:
        """Drop the ACL reference from an instance's NIC.

        Incus refuses to delete an ACL that any instance still names, so an
        instance meant to outlive its ACL has to let go of it first. The rest of
        the override stays: the device is re-pointed at a fresh ACL on reuse.
        """
        cleared = self.command(
            "config", "device", "unset", instance, "eth0", "security.acls", check=False
        )
        if cleared.returncode and not self._not_found(cleared):
            raise self._probe_error(f"detach network ACL from {instance}", cleared)

    def delete_acl(self, config: ProjectConfig) -> None:
        acl = self._host_acl_name(config)
        deleted = self._admin_acl_query("DELETE", acl, check=False)
        if deleted.returncode and not self._not_found(deleted):
            raise self._probe_error(f"delete network ACL {acl}", deleted)

    def create_instance(self, config: ProjectConfig) -> AclPolicy:
        if not self.image_exists(config.image):
            raise SandboxshError(
                f"base image {config.image!r} is missing; run `sandboxsh image build`"
            )
        self._check_disk_fits(config)
        self.command(
            "init",
            config.image,
            config.instance_name,
            "--vm",
            "--config",
            f"limits.cpu={config.resources.cpus}",
            "--config",
            f"limits.memory={config.resources.memory}",
            "--config",
            "security.secureboot=true",
            "--config",
            f"user.sandboxsh.config={config.path}",
            "--config",
            f"user.sandboxsh.name={config.name}",
            "--config",
            f"user.sandboxsh.immutable={config.immutable_fingerprint}",
            "--device",
            f"root,size={config.resources.disk}",
        )

        try:
            for index, mount in enumerate(config.mounts):
                self.command(
                    "config",
                    "device",
                    "add",
                    config.instance_name,
                    f"{WORKSPACE_DEVICE_PREFIX}{index}",
                    "disk",
                    *self._device_args(self._mount_device(mount)),
                )

            # Host-level agent skills are shared read-only; the guest links
            # them into each agent's configuration during instance init. Never
            # writable: the guest must not edit files in the host's home.
            for source_name, skills in host_skill_sources():
                self.command(
                    "config",
                    "device",
                    "add",
                    config.instance_name,
                    f"host-skills-{source_name}",
                    "disk",
                    f"source={skills}",
                    f"path={HOST_SKILLS_TARGET}/{source_name}",
                    "readonly=true",
                )

            # The same reasoning covers the host's user-level AGENTS.md: shared
            # read-only so every agent in the VM follows the host's rules.
            instructions = host_instruction_source()
            if instructions is not None:
                self.command(
                    "config",
                    "device",
                    "add",
                    config.instance_name,
                    "host-instructions",
                    "disk",
                    f"source={instructions}",
                    f"path={HOST_INSTRUCTIONS_TARGET}",
                    "readonly=true",
                )

            if config.agent_credentials:
                self.ensure_credentials_volume()
                self.command(
                    "config",
                    "device",
                    "add",
                    config.instance_name,
                    "agent-creds",
                    "disk",
                    f"pool={DEFAULT_POOL}",
                    f"source={CREDS_VOLUME}",
                    "path=/agent-creds",
                )

            policy = self.apply_acl(config)
            self.attach_acl(config)
            self.command("start", config.instance_name)
            self.wait_for_agent(config.instance_name)
            self.command(
                "exec",
                config.instance_name,
                "--",
                "cloud-init",
                "status",
                "--wait",
                check=False,
            )
            # After cloud-init, which rewrites /etc/hosts on first boot.
            self.pin_allowlist(policy, instance=config.instance_name)
            if config.agent_credentials:
                self.wait_for_mount(config.instance_name, "/agent-creds")
            self.command(
                "exec",
                config.instance_name,
                "--",
                "/usr/local/sbin/sandboxsh-instance-init",
                str(os.getuid()),
                str(os.getgid()),
            )
            self._ensure_time_sync(config.instance_name)
            self._configure_git(config.instance_name)
            self.sync_secrets(config)
            self._verify_guest(config.instance_name)
            return policy
        except Exception as error:
            self.command("delete", config.instance_name, "--force", check=False)
            try:
                self.delete_acl(config)
            except Exception as cleanup_error:
                error.add_note(f"ACL cleanup also failed: {cleanup_error}")
            raise

    def sync_comment_check(self, config: ProjectConfig) -> None:
        """Install the same harness checks on persistent guests without rebuilding them."""
        from .imagebuild import COMMENT_CHECK_FILES, packaged_guest_dir

        guest = packaged_guest_dir()
        self.command(
            "exec",
            config.instance_name,
            "--",
            "bash",
            "-c",
            """set -euo pipefail
dir=/opt/sandboxsh/comments
install -d -m 0755 "$dir"
bundle=$(cat)
for name in "$@"; do
    tmp=$(mktemp "$dir/.install.XXXXXXXX")
    trap 'rm -f -- "$tmp"' EXIT
    jq -ej --arg name "$name" '.[$name]' <<< "$bundle" > "$tmp"
    if cmp -s "$tmp" "$dir/$name"; then
        rm -f -- "$tmp"
    else
        chmod 0755 "$tmp"
        mv -fT "$tmp" "$dir/$name"
    fi
done
runuser -u dev -- "$dir/inline-comments-init.sh"
legacy=/etc/git-hooks/pre-commit
checksum=f3ce3a1aadb4b383c1d76530cd8ca740cbc016dc777433d4beb030848cc6c6b7
if [ -f "$legacy" ] && [ ! -L "$legacy" ] &&
    sha256sum --check --status <<< "$checksum  $legacy"; then
    rm -f -- "$legacy"
fi
""",
            "sandboxsh",
            *COMMENT_CHECK_FILES,
            input_text=json.dumps(
                {name: (guest / name).read_text() for name in COMMENT_CHECK_FILES}
            ),
            timeout=CONTROL_TIMEOUT,
        )

    def configure_remote_pi(self, config: ProjectConfig) -> None:
        gateway = load_gateway()
        if gateway is None:
            return
        from .imagebuild import packaged_guest_dir

        script = (packaged_guest_dir() / "remote-pi-init.sh").read_text()
        self.command(
            "exec",
            config.instance_name,
            "--",
            "bash",
            "-c",
            """set -euo pipefail
install -d -m 0755 /etc/sandboxsh
temporary="$(mktemp)"
trap 'rm -f "$temporary"' EXIT
cat > "$temporary"
install -m 0755 "$temporary" /usr/local/sbin/sandboxsh-remote-pi-init
printf '%s\\n' "$1" > /etc/sandboxsh/remote-pi.json
chmod 0644 /etc/sandboxsh/remote-pi.json
/usr/local/sbin/sandboxsh-remote-pi-init
""",
            "sandboxsh",
            json.dumps({"relay": gateway.url}),
            input_text=script,
            timeout=CONTROL_TIMEOUT,
        )

    def _check_disk_fits(self, config: ProjectConfig) -> None:
        """Refuse a root disk smaller than the image's before Incus does, in plain words.

        Block volumes cannot shrink, so Incus fails such an init with
        'Block volumes cannot be shrunk' after unpacking the image.
        """
        template = self.image_property(config.image, IMAGE_DISK_PROPERTY)
        if not template:
            return
        try:
            if parse_size(config.resources.disk) >= parse_size(template):
                return
        except SandboxshError:
            return
        raise SandboxshError(
            f"resources.disk {config.resources.disk} is smaller than the {template} root "
            f"disk of image {config.image!r}; a VM disk can only grow, so set "
            f"resources.disk to at least {template}"
        )

    # One secret value per exec, passed on stdin so it never appears in the
    # host or guest process argument lists.
    _WRITE_SECRET_SCRIPT = """set -euo pipefail
name="$1"
dir=""" + GUEST_SECRETS_DIR + """
install -d -m 0700 -o dev -g dev "$dir"
tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
cat > "$tmp"
install -m 0600 -o dev -g dev "$tmp" "$dir/$name"
"""

    def sync_secrets(self, config: ProjectConfig) -> None:
        """Converge the VM's secret files and on-demand loaders with the config.

        Declared secrets are read from the host keyring and written into the VM
        as 0600 files owned by `dev`; anything no longer declared is pruned, so
        removing a name from `"secrets"` (or `sandboxsh secret delete`) revokes
        it on the next `up`. The wrappers (glab-agent, git credential helper)
        load a value only when the tool runs — never into the shell environment.
        Fails closed when a declared secret is not in the keyring.
        """
        require_secrets(config.secrets, self.runner)
        for name in config.secrets:
            value = get_secret(name, self.runner)
            assert value is not None  # require_secrets just checked
            self.command(
                "exec",
                config.instance_name,
                "--",
                "bash",
                "-c",
                self._WRITE_SECRET_SCRIPT,
                "sandboxsh",
                name,
                input_text=value,
                timeout=CONTROL_TIMEOUT,
            )
        self.command(
            "exec",
            config.instance_name,
            "--",
            "bash",
            "-s",
            "--",
            *config.secrets,
            input_text=self._secrets_sync_script(config.secrets),
            timeout=CONTROL_TIMEOUT,
        )

    @staticmethod
    def _secrets_sync_script(names: tuple[str, ...]) -> str:
        """Prune undeclared files and wire the wrappers that load secrets on demand.

        The script text carries names and paths only; values were pushed
        separately above. The token is deliberately never exported into login
        shells: glab-agent loads it per glab invocation, the git credential
        helper reads the 0600 file, and a stale profile export is removed.
        The declared names arrive as argv; only the token NAME (never a value)
        is baked into the wrapper scripts.
        """
        token_name = gitlab_token_name(names) or "GITLAB_TOKEN"
        glab_agent = guest_glab_agent_script(token_name)
        helper = guest_gitlab_credential_helper(token_name)
        note = guest_secrets_note(names)
        wanted = "yes" if gitlab_token_name(names) else "no"
        return f"""set -euo pipefail
dir={GUEST_SECRETS_DIR}
want_gitlab={wanted}
keep=" $@ "
if [ -d "$dir" ]; then
    for f in "$dir"/*; do
        [ -f "$f" ] || continue
        case "$keep" in
            *" $(basename "$f") "*) ;;
            *) rm -f "$f" ;;
        esac
    done
fi
rm -f /etc/profile.d/sandboxsh-secrets.sh
tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
if [ "$#" -gt 0 ]; then
    cat > "$tmp" <<'NOTE'
{note}NOTE
    install -m 0644 -o dev -g dev "$tmp" {GUEST_SECRETS_NOTE}
else
    rm -f {GUEST_SECRETS_NOTE}
fi
if [ "$want_gitlab" = yes ]; then
    cat > "$tmp" <<'GLAB_AGENT'
{glab_agent}GLAB_AGENT
    install -m 0755 "$tmp" {GUEST_GLAB_AGENT}
    cat > "$tmp" <<'HELPER'
{helper}HELPER
    install -m 0755 "$tmp" {GITLAB_CREDENTIAL_HELPER}
    key=credential.https://gitlab.com.helper
    if ! runuser -u dev -- git config --global --get "$key" >/dev/null 2>&1; then
        runuser -u dev -- git config --global --add "$key" {GITLAB_CREDENTIAL_HELPER}
    fi
else
    rm -f {GUEST_GLAB_AGENT} {GITLAB_CREDENTIAL_HELPER}
    key=credential.https://gitlab.com.helper
    current="$(runuser -u dev -- git config --global --get "$key" 2>/dev/null || true)"
    if [ "$current" = "{GITLAB_CREDENTIAL_HELPER}" ]; then
        runuser -u dev -- git config --global --unset "$key"
    fi
fi
"""

    def sync_agent_init(self, config: ProjectConfig) -> None:
        """Re-run the guest agent-init on an existing VM.

        Host skills and instructions are mounted read-only, but the symlinks
        into each agent's skill directory are created by agent-init, which the
        host only runs at instance creation. Re-running it on `up` links newly
        added host skills without a `recreate`. Images too old to have the
        script are skipped silently.
        """
        probe = self.command(
            "exec",
            config.instance_name,
            "--",
            "test",
            "-x",
            "/usr/local/sbin/sandboxsh-agent-init",
            check=False,
        )
        if probe.returncode != 0:
            return
        self.command(
            "exec",
            config.instance_name,
            "--",
            "/usr/local/sbin/sandboxsh-agent-init",
            timeout=CONTROL_TIMEOUT,
        )

    def _configure_git(self, instance: str) -> None:
        for key in ("user.name", "user.email", "init.defaultBranch", "pull.rebase"):
            result = self.runner.run(["git", "config", "--global", "--get", key], check=False)
            value = result.stdout.strip()
            if not value:
                continue
            self.command(
                "exec",
                instance,
                "--",
                "runuser",
                "-u",
                "dev",
                "--",
                "git",
                "config",
                "--global",
                key,
                value,
            )

    def _ensure_time_sync(self, instance: str) -> None:
        """Sync the guest clock from internet NTP.

        VMs boot with a stale system clock; the image bakes in systemd-timesyncd,
        and this also covers instances created from older images without it.
        """
        self.command(
            "exec",
            instance,
            "--",
            "bash",
            "-c",
            "if ! dpkg -s systemd-timesyncd >/dev/null 2>&1; then "
            "apt-get update -qq && "
            "DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
            "--no-install-recommends systemd-timesyncd; "
            "fi; "
            "systemctl enable --now systemd-timesyncd.service && "
            "timedatectl set-ntp true",
        )

    def _verify_guest(self, instance: str) -> None:
        result = self.command(
            "exec",
            instance,
            "--",
            "runuser",
            "-u",
            "dev",
            "--",
            "docker",
            "compose",
            "version",
            check=False,
        )
        if result.returncode:
            raise SandboxshError("Docker Compose verification failed in the VM")
        socket_check = self.command(
            "exec",
            instance,
            "--",
            "test",
            "!",
            "-S",
            "/var/run/incus/unix.socket",
            check=False,
        )
        if socket_check.returncode:
            raise SandboxshError("host Incus socket is unexpectedly visible in the VM")

    def start(self, config: ProjectConfig) -> None:
        status = self.instance_status(config.instance_name)
        if status is None:
            raise SandboxshError(f"instance disappeared before start: {config.instance_name}")
        if status.lower() != "running":
            self.command("start", config.instance_name)
        self.wait_for_agent(config.instance_name)

    def stop(self, config: ProjectConfig) -> None:
        status = self.instance_status(config.instance_name)
        if status is None or status.lower() == "stopped":
            return
        self.command("stop", config.instance_name, "--force")

    def destroy(self, config: ProjectConfig) -> None:
        if self.exists(config.instance_name):
            self.command("delete", config.instance_name, "--force")
            if self.exists(config.instance_name):
                raise SandboxshError(f"Incus did not delete {config.instance_name}")
        self.delete_acl(config)

    @staticmethod
    def _global_ipv4(interface: dict | None) -> str | None:
        for address in (interface or {}).get("addresses", []):
            if address.get("family") == "inet" and address.get("scope") == "global":
                return address.get("address")
        return None

    def guest_ip(self, config: ProjectConfig) -> str | None:
        """Find the address the VM holds on the Incus bridge.

        `eth0` is the Incus *device* name; the agent reports the guest's own
        interface names, which on the Debian cloud image is `enp5s0`. Picking by
        name is not enough either: the guest runs Docker, so `docker0` and every
        compose `br-*` bridge also carry a global IPv4 that the host cannot
        reach. Match the NIC's MAC instead, which names exactly one interface.
        """
        record = self._instance_record(config.instance_name)
        if record is None:
            return None
        interfaces = (record.get("state") or {}).get("network")
        if not isinstance(interfaces, dict):
            return None

        hwaddr = self.command(
            "config", "get", config.instance_name, "volatile.eth0.hwaddr", check=False
        )
        wanted = hwaddr.stdout.strip().lower()
        if wanted:
            for interface in interfaces.values():
                if str((interface or {}).get("hwaddr", "")).lower() == wanted:
                    return self._global_ipv4(interface)

        # No recorded MAC: fall back to the first interface that is neither
        # loopback nor one of the guest's own container bridges.
        for name in sorted(interfaces):
            if name == "lo" or name.startswith(GUEST_LOCAL_INTERFACES):
                continue
            address = self._global_ipv4(interfaces[name])
            if address:
                return address
        return None

    def shell_argv(self, config: ProjectConfig) -> list[str]:
        workdir = shlex.quote(config.workdir)
        return [
            "incus",
            "--force-local",
            "--project",
            self.project,
            "exec",
            config.instance_name,
            "--",
            "runuser",
            "-u",
            "dev",
            "--",
            "env",
            PNPM_STORE_ENV,
            "bash",
            "-lc",
            f"cd {workdir} && exec bash -l",
        ]

    def exec_environment(self, command: tuple[str, ...]) -> dict[str, str]:
        """Build the host wrapper environment for a guest command.

        Agent processes are hidden behind `incus exec`, so Herdr cannot inspect
        them directly. Tag known interactive agent launches on the host-visible
        wrapper; all other commands retain the ordinary isolated Incus client
        environment.
        """
        environment = dict(self.environment)
        # Do not let a globally exported hint misclassify ordinary guest commands.
        environment.pop("HERDR_AGENT", None)
        if command:
            agent = Path(command[0]).name
            if agent in HERDR_AGENT_COMMANDS:
                environment["HERDR_AGENT"] = agent
        return environment

    def exec_argv(self, config: ProjectConfig, command: tuple[str, ...]) -> list[str]:
        if not command:
            raise SandboxshError("exec requires a command after --")
        script = 'cd "$1"; shift; exec "$@"'
        return [
            "incus",
            "--force-local",
            "--project",
            self.project,
            "exec",
            config.instance_name,
            "--",
            "runuser",
            "-u",
            "dev",
            "--",
            "env",
            PNPM_STORE_ENV,
            "bash",
            "-lc",
            script,
            "sandboxsh",
            config.workdir,
            *command,
        ]

    def load_docker_archive(self, config: ProjectConfig, archive: BinaryIO) -> str:
        """Stream prebuilt images to Docker in the guest over the Incus agent."""
        return self.command(
            "exec",
            config.instance_name,
            "--mode=non-interactive",
            "--",
            "docker",
            "image",
            "load",
            stdin=archive,
        ).stdout

    def build_image(
        self,
        *,
        image: str = "sandboxsh/base",
        source: str = "images:debian/13/cloud",
    ) -> AclPolicy | None:
        """Build and publish the golden image with the incremental stage cache."""
        from .imagebuild import ImageBuilder

        report = ImageBuilder(self).build(image, source)
        return report.policy
