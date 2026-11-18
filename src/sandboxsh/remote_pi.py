from __future__ import annotations

import ipaddress
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path

from .config import FirewallEntry
from .errors import SandboxshError
from .process import Runner

PROXY = Path("/usr/lib/systemd/systemd-socket-proxyd")
UNIT = "sandboxsh-remote-pi"


def config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))


def gateway_path() -> Path:
    return config_home() / "sandboxsh" / "remote-pi.json"


@dataclass(frozen=True)
class Gateway:
    address: str
    port: int = 3001
    upstream_port: int = 3000

    def __post_init__(self) -> None:
        try:
            address = ipaddress.IPv4Address(self.address)
        except ipaddress.AddressValueError as exc:
            raise SandboxshError("remote-pi gateway requires an IPv4 bridge address") from exc
        if not address.is_private or any(
            (
                address.is_loopback,
                address.is_link_local,
                address.is_multicast,
                address.is_unspecified,
            )
        ):
            raise SandboxshError("remote-pi gateway must bind a private bridge address")
        for port in (self.port, self.upstream_port):
            if type(port) is not int or not 1024 < port <= 65535:
                raise SandboxshError("remote-pi gateway ports must be between 1025 and 65535")

    @property
    def url(self) -> str:
        return f"http://{self.address}:{self.port}"


def load_gateway() -> Gateway | None:
    path = gateway_path()
    if not path.exists():
        return None
    try:
        return Gateway(**json.loads(path.read_text()))
    except (OSError, ValueError, TypeError) as exc:
        raise SandboxshError(f"invalid remote-pi gateway configuration: {path}") from exc


def gateway_endpoints() -> tuple[FirewallEntry, ...]:
    gateway = load_gateway()
    if gateway is None:
        return ()
    return (FirewallEntry(gateway.address, (gateway.port,), allow_private=True),)


def _write_changed(path: Path, text: str, mode: int = 0o600) -> bool:
    if path.exists() and path.read_text() == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(text)
    temporary.chmod(mode)
    temporary.replace(path)
    return True


def setup_gateway(gateway: Gateway, runner: Runner) -> None:
    if not PROXY.is_file():
        raise SandboxshError(f"remote-pi gateway requires {PROXY}")
    directory = config_home() / "systemd" / "user"
    socket_changed = _write_changed(
        directory / f"{UNIT}.socket",
        f"""[Unit]
Description=sandboxsh bridge-only remote-pi relay

[Socket]
ListenStream={gateway.address}:{gateway.port}
FreeBind=yes

[Install]
WantedBy=sockets.target
""",
        0o644,
    )
    service_changed = _write_changed(
        directory / f"{UNIT}.service",
        f"""[Unit]
Description=sandboxsh remote-pi loopback proxy
Requires={UNIT}.socket
After={UNIT}.socket

[Service]
ExecStart={PROXY} 127.0.0.1:{gateway.upstream_port}
NoNewPrivileges=yes
PrivateTmp=yes
RestrictAddressFamilies=AF_INET AF_UNIX
""",
        0o644,
    )
    if socket_changed or service_changed:
        runner.run(["systemctl", "--user", "daemon-reload"])
    if socket_changed:
        runner.run(["systemctl", "--user", "restart", f"{UNIT}.socket"])
    if service_changed:
        runner.run(["systemctl", "--user", "stop", f"{UNIT}.service"])
    runner.run(["systemctl", "--user", "enable", "--now", f"{UNIT}.socket"])
    _write_changed(gateway_path(), json.dumps(asdict(gateway), indent=2) + "\n")
