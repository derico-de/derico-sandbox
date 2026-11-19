"""Host-side named secrets, stored in the freedesktop Secret Service (keyring).

`sandboxsh secret set NAME` writes the value with libsecret's `secret-tool`
under the attributes `service=sandboxsh account=<NAME>`. No plaintext file ever
lands under `~/.config/sandboxsh` — a path every host process running as the
user could read — and the keyring only answers while the desktop session has
it unlocked, so host agents cannot retrieve secrets on their own.

Projects declare secret *names* in `.sandboxsh.json`; `sandboxsh up` reads the
values from the keyring and pushes them into the VM over the `incus exec` stdin
stream. Inside the VM the value sits in a 0600 file and is loaded only when it
is needed: `glab-agent` exports `GITLAB_TOKEN` solely for `glab`, and the git
credential helper reads the file for gitlab.com HTTPS — the token is never
exported into login shells, shell history, or the agent's general environment.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

from .errors import ConfigError, SandboxshError
from .process import Result, Runner

SECRET_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]{0,63}")
MAX_SECRET_BYTES = 64 * 1024

# Keyring attribute namespace used by every sandboxsh secret.
SERVICE = "sandboxsh"

GUEST_SECRETS_DIR = "/home/dev/.config/sandboxsh/secrets"
GUEST_SECRETS_NOTE = "/home/dev/.config/sandboxsh/SECRETS.md"
GUEST_GLAB_AGENT = "/usr/local/bin/glab-agent"
GITLAB_CREDENTIAL_HELPER = "/usr/local/bin/sandboxsh-git-credential-gitlab"


def state_home() -> Path:
    # Same location as security.state_home(); kept local so config.py can import
    # this module without a circular import through security.py.
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "sandboxsh"


def plaintext_store() -> Path:
    """The retired file store; its existence means readable secrets on disk."""
    return state_home() / "secrets"


def assert_no_plaintext_store() -> None:
    store = plaintext_store()
    if store.is_dir() and any(store.iterdir()):
        raise SandboxshError(
            f"plaintext secret files exist in {store} and are readable by every host "
            "process. Delete that directory, then re-run `sandboxsh secret set ...` "
            "to store secrets in the desktop keyring instead."
        )


def validate_secret_name(name: Any) -> str:
    if not isinstance(name, str) or SECRET_NAME_RE.fullmatch(name) is None:
        raise ConfigError(
            f"invalid secret name {name!r}: use uppercase env-var style "
            "[A-Z_][A-Z0-9_]* with at most 64 characters"
        )
    return name


def parse_secret_names(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ConfigError('"secrets" must be an array of secret names')
    names: list[str] = []
    for entry in value:
        name = validate_secret_name(entry)
        if name in names:
            raise ConfigError(f'duplicate entry in "secrets": {name}')
        names.append(name)
    return tuple(names)


def _secret_tool() -> str:
    path = shutil.which("secret-tool")
    if path is None:
        raise SandboxshError(
            "secret-tool not found; install libsecret-tools (sudo apt install libsecret-tools)"
        )
    return path


def _run_secret_tool(runner: Runner, args: list[str], *, input_text: str | None = None) -> Result:
    try:
        return runner.run([_secret_tool(), *args], input_text=input_text, check=False)
    except FileNotFoundError as exc:
        raise SandboxshError(
            "secret-tool not found; install libsecret-tools (sudo apt install libsecret-tools)"
        ) from exc


# Default (login) collection of the freedesktop Secret Service.
DEFAULT_COLLECTION = "/org/freedesktop/secrets/collection/login"


def _require_ok(result: Result, action: str) -> None:
    if result.returncode:
        detail = result.stderr.strip() or f"exit code {result.returncode}"
        hint = ""
        if "locked" in detail.lower():
            hint = (
                " The keyring is locked in this session — run `sandboxsh secret unlock` "
                "here (no-echo prompt), or make it persistent with `sudo pam-auth-update` "
                "and enabling the GNOME keyring module (`session optional "
                "pam_gnome_keyring.so` in /etc/pam.d/common-session), then log in again."
            )
        raise SandboxshError(
            f"cannot {action} in the desktop keyring ({detail}); the session needs an "
            f"unlocked keyring (login keyring) — your regular terminal outside any sandbox{hint}"
        )


def set_secret(name: str, value: str, runner: Runner) -> None:
    validate_secret_name(name)
    if not value:
        raise SandboxshError("secret value must not be empty")
    if "\x00" in value:
        raise SandboxshError("secret value must not contain NUL bytes")
    if len(value.encode()) > MAX_SECRET_BYTES:
        raise SandboxshError(f"secret {name} exceeds {MAX_SECRET_BYTES} bytes")
    result = _run_secret_tool(
        runner,
        ["store", f"--label=sandboxsh secret {name}", "service", SERVICE, "account", name],
        input_text=value,
    )
    _require_ok(result, f"store {name}")


def get_secret(name: str, runner: Runner) -> str | None:
    result = _run_secret_tool(runner, ["lookup", "service", SERVICE, "account", name])
    if result.returncode and result.stderr.strip():
        _require_ok(result, f"look up {name}")  # locked keyring, no Secret Service, ...
    # A nonzero exit with empty stderr means "no such item"; lookup prints the
    # secret plus a trailing newline, which is stripped so the value stays
    # byte-identical to what was stored.
    return result.stdout.removesuffix("\n") or None


def list_secrets(runner: Runner) -> list[str]:
    result = _run_secret_tool(runner, ["search", "--all", "service", SERVICE])
    _require_ok(result, "list secrets")
    # Attribute lines arrive on stdout or stderr depending on the libsecret
    # version, and the item body may even echo the secret value — only the
    # attribute lines are parsed, so no value is ever exposed.
    text = f"{result.stdout}\n{result.stderr}"
    names = set()
    for line in text.splitlines():
        if line.startswith("attribute.account = "):
            account = line.split("=", 1)[1].strip()
            if SECRET_NAME_RE.fullmatch(account):
                names.add(account)
    return sorted(names)


def delete_secret(name: str, runner: Runner) -> bool:
    result = _run_secret_tool(runner, ["clear", "service", SERVICE, "account", name])
    _require_ok(result, f"delete {name}")
    try:
        return int(result.stdout.strip() or "0") > 0
    except ValueError:
        return False


def missing_secrets(names: tuple[str, ...], runner: Runner) -> list[str]:
    return [name for name in names if get_secret(name, runner) is None]


def keyring_locked(runner: Runner) -> bool | None:
    """Locked state of the default collection; None when it cannot be queried."""
    result = runner.run(
        [
            "busctl", "--user", "get-property", "org.freedesktop.secrets",
            DEFAULT_COLLECTION, "org.freedesktop.Secret.Collection", "Locked",
        ],
        check=False,
    )
    if result.returncode:
        return None
    return result.stdout.strip().endswith("true")


def unlock_keyring(password: str, runner: Runner, timeout: float = 10.0) -> bool:
    """Unlock the default collection for this session; the password goes via stdin only."""
    runner.run(
        ["gnome-keyring-daemon", "--unlock", "--components=secrets"],
        input_text=password,
        check=False,
    )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if keyring_locked(runner) is False:
            return True
        time.sleep(0.2)
    return False


def migrate_plaintext_store(runner: Runner) -> list[str]:
    """Move files from the retired plaintext store into the keyring, then delete them.

    Values are piped file-to-secret-tool and never printed or logged; a file is
    deleted only after the keyring lookup returns the same value.
    """
    store = plaintext_store()
    if not store.is_dir():
        return []
    migrated: list[str] = []
    for entry in sorted(store.iterdir()):
        if not entry.is_file():
            continue
        name = validate_secret_name(entry.name)
        value = entry.read_text().rstrip("\r\n")
        set_secret(name, value, runner)
        if get_secret(name, runner) != value:
            raise SandboxshError(f"keyring roundtrip mismatch for {name}; plaintext file kept")
        entry.unlink()
        migrated.append(name)
    return migrated


def require_secrets(names: tuple[str, ...], runner: Runner) -> None:
    """Fail closed: never boot a box that declares a secret the keyring lacks."""
    assert_no_plaintext_store()
    missing = missing_secrets(names, runner)
    if missing:
        raise SandboxshError(
            f"project declares secret(s) missing from the desktop keyring: {', '.join(missing)}; "
            f"run `sandboxsh secret set {missing[0]}` first "
            "(the value is read from a prompt or stdin, never from argv)"
        )


def gitlab_token_name(names: tuple[str, ...] | list[str]) -> str | None:
    """The declared secret that carries the GitLab token, e.g. GITLAB_TOKEN_BPG."""
    for name in names:
        if name.startswith("GITLAB") and "TOKEN" in name:
            return name
    return None


def guest_glab_agent_script(token_name: str) -> str:
    """The in-box wrapper: the token exists only inside the glab process."""
    return f"""#!/bin/bash
set +x
token_file={GUEST_SECRETS_DIR}/{token_name}
if ! token="$(cat "$token_file" 2>/dev/null)" || [[ -z "$token" ]]; then
    printf '%s\\n' 'Could not load the GitLab agent token.' >&2
    exit 1
fi
glab="$(command -v glab || true)"
if [[ -z "$glab" ]]; then
    printf '%s\\n' 'glab is not installed in this box.' >&2
    exit 1
fi
GITLAB_HOST=gitlab.com GITLAB_TOKEN="$token" exec "$glab" "$@"
"""


def guest_gitlab_credential_helper(token_name: str) -> str:
    """Git credential helper for gitlab.com HTTPS; reads the 0600 token file."""
    return f"""#!/bin/sh
# sandboxsh: answer git credential requests for GitLab from the pushed token file.
host=
while IFS='=' read -r key value; do
    [ "$key" = "host" ] && host="$value"
done
case "$host" in
    gitlab.com|*.gitlab.com)
        if [ -r {GUEST_SECRETS_DIR}/{token_name} ]; then
            printf 'username=oauth2\\npassword=%s\\n' "$(cat {GUEST_SECRETS_DIR}/{token_name})"
        fi
        ;;
esac
"""


def guest_secrets_note(names: tuple[str, ...]) -> str:
    """In-box usage note for agents: secrets are files + wrappers, not env vars."""
    token_name = gitlab_token_name(names) or "GITLAB_TOKEN"
    return f"""# sandboxsh secrets in this box

The project's `.sandboxsh.json` declares secrets by name (`"secrets"`):
{", ".join(names)}. Each value is stored here as a 0600 file, one per name.
They are intentionally NOT exported into the shell environment — do not
expect `$GITLAB_TOKEN` to be set.

Use them through the wrappers instead:

- `glab-agent <glab args>` — `/usr/local/bin/glab-agent` loads the GitLab token
  only for the `glab` process, e.g. `glab-agent mr create`, `glab-agent api user`
- `git` over HTTPS to gitlab.com authenticates automatically via the installed
  credential helper (username `oauth2`); SSH remotes need the account's SSH key

For direct API calls prefer `glab-agent api <path>`. Only if a tool truly
needs the raw token, read the file without putting it into argv or history:

    curl -H @<(printf 'PRIVATE-TOKEN: %s' "$(cat {GUEST_SECRETS_DIR}/{token_name})") \\
        https://gitlab.com/api/v4/user
"""


def host_glab_agent_script(token_name: str) -> str:
    """Host wrapper: loads the token from the keyring only when glab runs."""
    return f"""#!/bin/bash
set +x
if ! token="$(secret-tool lookup service {SERVICE} account {token_name})" || [[ -z "$token" ]]; then
    printf '%s\\n' 'Could not load the GitLab agent token (keyring locked or secret not set).' >&2
    exit 1
fi
glab="$(command -v glab || true)"
if [[ -z "$glab" ]]; then
    printf '%s\\n' 'glab not found on PATH (e.g. sudo apt install glab).' >&2
    exit 1
fi
GITLAB_HOST=gitlab.com GITLAB_TOKEN="$token" exec "$glab" "$@"
"""


def install_host_glab_agent(token_name: str) -> Path:
    """Write ~/.local/bin/glab-agent (0700); the wrapper itself holds no secret."""
    target = Path.home() / ".local/bin/glab-agent"
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(host_glab_agent_script(token_name))
    temporary.chmod(0o700)
    os.replace(temporary, target)
    return target
