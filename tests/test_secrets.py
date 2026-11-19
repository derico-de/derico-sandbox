import json
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner
from fakes import KeyedRunner

from sandboxsh.cli import cli
from sandboxsh.config import load_config
from sandboxsh.errors import ConfigError, SandboxshError
from sandboxsh.incus import Incus
from sandboxsh.process import Result
from sandboxsh.secrets import (
    GITLAB_CREDENTIAL_HELPER,
    GUEST_GLAB_AGENT,
    GUEST_SECRETS_DIR,
    GUEST_SECRETS_NOTE,
    assert_no_plaintext_store,
    delete_secret,
    get_secret,
    gitlab_token_name,
    guest_gitlab_credential_helper,
    guest_glab_agent_script,
    guest_secrets_note,
    host_glab_agent_script,
    install_host_glab_agent,
    keyring_locked,
    list_secrets,
    migrate_plaintext_store,
    missing_secrets,
    parse_secret_names,
    plaintext_store,
    require_secrets,
    set_secret,
    unlock_keyring,
    validate_secret_name,
)


class SecretToolRunner:
    """Records secret-tool calls and answers lookups from a dict."""

    def __init__(self, stored: dict[str, str] | None = None, fail: bool = False):
        self.stored = stored if stored is not None else {}
        self.fail = fail
        self.commands: list[list[str]] = []
        self.kwargs: list[dict] = []

    def run(self, command, **kwargs):
        command = [str(part) for part in command]
        self.commands.append(command)
        self.kwargs.append(kwargs)
        assert command[0].endswith("secret-tool")
        action = command[1]
        if self.fail:
            return Result("", "Cannot retrieve secret from a locked collection", 1)
        if action == "store":
            account = command[command.index("account") + 1]
            self.stored[account] = kwargs.get("input_text") or ""
            return Result("", "", 0)
        if action == "lookup":
            account = command[command.index("account") + 1]
            return Result(self.stored.get(account, ""), "", 0)
        if action == "search":
            # libsecret prints the item body (including the echoed secret!) on
            # stdout and the attribute lines on stderr; only attributes may be
            # parsed so a value is never exposed.
            body = "".join(
                f"[/{i}]\nlabel = sandboxsh secret {n}\nsecret = {v}\n"
                for i, (n, v) in enumerate(sorted(self.stored.items()))
            )
            attrs = "".join(
                f"attribute.service = sandboxsh\nattribute.account = {n}\n"
                for n in sorted(self.stored)
            )
            return Result(body, attrs, 0)
        if action == "clear":
            account = command[command.index("account") + 1]
            removed = 1 if self.stored.pop(account, None) is not None else 0
            return Result(f"{removed}\n", "", 0)
        raise AssertionError(f"unexpected secret-tool action {action}")

    def exec(self, command, *, env=None):
        raise AssertionError("secret commands must not exec interactively")


def test_secret_names_must_be_env_var_style() -> None:
    assert validate_secret_name("GITLAB_TOKEN") == "GITLAB_TOKEN"
    for bad in ("", "gitlab_token", "1TOKEN", "TOK EN", "TOK-EN", "TÖKEN", "A" * 65):
        with pytest.raises(ConfigError):
            validate_secret_name(bad)


def test_parse_secret_names_validates_and_rejects_duplicates() -> None:
    assert parse_secret_names(None) == ()
    assert parse_secret_names(["GITLAB_TOKEN", "API_KEY"]) == ("GITLAB_TOKEN", "API_KEY")
    with pytest.raises(ConfigError):
        parse_secret_names("GITLAB_TOKEN")
    with pytest.raises(ConfigError):
        parse_secret_names(["GITLAB_TOKEN", "GITLAB_TOKEN"])
    with pytest.raises(ConfigError):
        parse_secret_names([42])


def test_set_secret_stores_via_secret_tool_stdin_only() -> None:
    runner = SecretToolRunner()
    set_secret("GITLAB_TOKEN", "glpat-test", runner)
    assert runner.commands[0][0].endswith("secret-tool")
    assert runner.commands[0][1:] == [
        "store", "--label=sandboxsh secret GITLAB_TOKEN",
        "service", "sandboxsh", "account", "GITLAB_TOKEN",
    ]
    assert runner.kwargs[0]["input_text"] == "glpat-test"
    assert get_secret("GITLAB_TOKEN", runner) == "glpat-test"
    assert list_secrets(runner) == ["GITLAB_TOKEN"]
    assert missing_secrets(("GITLAB_TOKEN", "OTHER"), runner) == ["OTHER"]
    assert delete_secret("GITLAB_TOKEN", runner) is True
    assert delete_secret("GITLAB_TOKEN", runner) is False
    assert get_secret("GITLAB_TOKEN", runner) is None


def test_set_secret_rejects_empty_oversized_and_locked_keyring() -> None:
    runner = SecretToolRunner()
    with pytest.raises(SandboxshError):
        set_secret("GITLAB_TOKEN", "", runner)
    with pytest.raises(SandboxshError):
        set_secret("GITLAB_TOKEN", "x" * (64 * 1024 + 1), runner)
    locked = SecretToolRunner(fail=True)
    with pytest.raises(SandboxshError, match="keyring"):
        set_secret("GITLAB_TOKEN", "glpat-test", locked)
    with pytest.raises(SandboxshError, match="keyring"):
        get_secret("GITLAB_TOKEN", locked)


def test_plaintext_store_is_refused(tmp_path: Path) -> None:
    store = plaintext_store()
    store.mkdir(parents=True)
    (store / "GITLAB_TOKEN").write_text("glpat-on-disk")
    runner = SecretToolRunner()
    with pytest.raises(SandboxshError, match="plaintext"):
        assert_no_plaintext_store()
    # require_secrets guards `up`; the CLI secret commands guard set/list/check.
    # set_secret itself stays unguarded so `secret migrate` can move files first.
    with pytest.raises(SandboxshError, match="plaintext"):
        require_secrets(("GITLAB_TOKEN",), runner)
    (store / "GITLAB_TOKEN").unlink()
    assert_no_plaintext_store()  # empty dir is fine


def test_get_secret_distinguishes_not_found_from_locked_keyring() -> None:
    class NotFoundRunner:
        def run(self, command, **kwargs):
            return Result("", "", 1)  # exit 1 with empty stderr: no such item

    assert get_secret("GITLAB_TOKEN", NotFoundRunner()) is None
    with pytest.raises(SandboxshError, match="keyring"):
        get_secret("GITLAB_TOKEN", SecretToolRunner(fail=True))


def test_migrate_moves_plaintext_files_into_keyring_and_deletes_them(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    store = plaintext_store()
    store.mkdir(parents=True)
    (store / "GITLAB_TOKEN").write_text("glpat-file\n")
    (store / "API_KEY").write_text("key123")
    runner = SecretToolRunner()

    migrated = migrate_plaintext_store(runner)

    assert migrated == ["API_KEY", "GITLAB_TOKEN"]
    assert get_secret("GITLAB_TOKEN", runner) == "glpat-file"  # trailing newline stripped
    assert get_secret("API_KEY", runner) == "key123"
    assert not any(store.iterdir())
    assert_no_plaintext_store()


class UnlockRunner:
    """Answers busctl Locked queries; records the daemon unlock call."""

    def __init__(self, states: list[str]):
        self.states = list(states)
        self.commands: list[list[str]] = []
        self.kwargs: list[dict] = []

    def run(self, command, **kwargs):
        command = [str(part) for part in command]
        self.commands.append(command)
        self.kwargs.append(kwargs)
        if command[0] == "gnome-keyring-daemon":
            assert kwargs["input_text"] == "s3cret-pw"  # stdin only, never argv
            return Result("", "", 0)
        if command[0] == "busctl":
            state = self.states.pop(0) if self.states else "true"
            return Result(f"b {state}\n", "", 0)
        raise AssertionError(command)


def test_keyring_locked_parsing() -> None:
    runner = UnlockRunner(["true"])
    assert keyring_locked(runner) is True
    runner = UnlockRunner(["false"])
    assert keyring_locked(runner) is False

    class BrokenRunner:
        def run(self, command, **kwargs):
            return Result("", "no bus", 1)

    assert keyring_locked(BrokenRunner()) is None


def test_unlock_keyring_polls_until_unlocked(monkeypatch) -> None:
    import sandboxsh.secrets as secrets_mod

    monkeypatch.setattr(secrets_mod.time, "sleep", lambda _s: None)
    runner = UnlockRunner(["true", "true", "false"])
    assert unlock_keyring("s3cret-pw", runner, timeout=5) is True
    assert runner.commands[0][:2] == ["gnome-keyring-daemon", "--unlock"]
    assert "s3cret-pw" not in runner.commands[0]

    always_locked = UnlockRunner(["true"] * 100)
    assert unlock_keyring("s3cret-pw", always_locked, timeout=0.5) is False


def test_locked_keyring_error_points_at_secret_unlock() -> None:
    with pytest.raises(SandboxshError, match="sandboxsh secret unlock"):
        set_secret("GITLAB_TOKEN", "glpat-x", SecretToolRunner(fail=True))


def test_secret_unlock_command_uses_no_echo_prompt(tmp_path: Path, monkeypatch) -> None:
    import getpass

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(getpass, "getpass", lambda _prompt: "s3cret-pw")
    states = ["true", "false"]

    class Runner:
        def __init__(self):
            self.commands: list[list[str]] = []

        def run(self, command, **kwargs):
            command = [str(part) for part in command]
            self.commands.append(command)
            if command[0] == "gnome-keyring-daemon":
                return Result("", "", 0)
            if command[0] == "busctl":
                return Result(f"b {states.pop(0) if states else 'false'}\n", "", 0)
            return Result("", "", 0)

        def exec(self, command, *, env=None):
            raise AssertionError("not interactive")

    monkeypatch.setattr("sandboxsh.cli.Runner", Runner)
    import sandboxsh.secrets as secrets_mod

    monkeypatch.setattr(secrets_mod.time, "sleep", lambda _s: None)
    result = CliRunner().invoke(cli, ["secret", "unlock"])
    assert result.exit_code == 0, result.output
    assert "unlocked" in result.output


def test_require_secrets_fails_closed_and_names_the_command() -> None:
    runner = SecretToolRunner({"GITLAB_TOKEN": "glpat-test"})
    require_secrets(("GITLAB_TOKEN",), runner)
    with pytest.raises(SandboxshError, match="sandboxsh secret set OTHER"):
        require_secrets(("GITLAB_TOKEN", "OTHER"), runner)


def assert_bash_ok(script: str) -> None:
    result = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def test_guest_wrappers_load_the_token_only_when_the_tool_runs() -> None:
    glab_agent = guest_glab_agent_script("GITLAB_TOKEN")
    helper = guest_gitlab_credential_helper("GITLAB_TOKEN")
    host_wrapper = host_glab_agent_script("GITLAB_TOKEN")
    for script in (glab_agent, helper, host_wrapper):
        assert_bash_ok(script)
        assert "glpat" not in script  # no value is ever baked into a script

    # glab-agent exports the token only into the glab process environment.
    assert f'token_file={GUEST_SECRETS_DIR}/GITLAB_TOKEN' in glab_agent
    # The in-box note tells agents the token is not an env var.
    note = guest_secrets_note(("GITLAB_TOKEN",))
    assert "NOT exported into the shell environment" in note
    assert "glab-agent <glab args>" in note
    assert "glpat" not in note
    assert 'GITLAB_HOST=gitlab.com GITLAB_TOKEN="$token" exec "$glab" "$@"' in glab_agent
    # The credential helper reads the 0600 file, not an exported env var.
    assert f'[ -r {GUEST_SECRETS_DIR}/GITLAB_TOKEN ]' in helper
    assert "GITLAB_TOKEN:-" not in helper
    # The host wrapper reads the keyring, not a file.
    assert "secret-tool lookup service sandboxsh account GITLAB_TOKEN" in host_wrapper


def test_gitlab_token_name_accepts_suffixed_names() -> None:
    assert gitlab_token_name(("GITLAB_TOKEN",)) == "GITLAB_TOKEN"
    assert gitlab_token_name(("API_KEY", "GITLAB_TOKEN_BPG")) == "GITLAB_TOKEN_BPG"
    assert gitlab_token_name(("API_KEY",)) is None
    # The suffixed name is baked into the wrappers, never a value.
    bpg_path = f"{GUEST_SECRETS_DIR}/GITLAB_TOKEN_BPG"
    assert bpg_path in guest_glab_agent_script("GITLAB_TOKEN_BPG")
    assert bpg_path in guest_gitlab_credential_helper("GITLAB_TOKEN_BPG")
    assert "account GITLAB_TOKEN_BPG" in host_glab_agent_script("GITLAB_TOKEN_BPG")


def test_install_host_glab_agent_writes_0700_wrapper(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    target = install_host_glab_agent("GITLAB_TOKEN")
    assert target == tmp_path / ".local/bin/glab-agent"
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    assert_bash_ok(target.read_text())


def write_config(tmp_path: Path, secrets: list[str]) -> Path:
    path = tmp_path / ".sandboxsh.json"
    path.write_text(json.dumps({"name": "demo", "dirs": ["."], "secrets": secrets}))
    return path


def test_config_parses_secrets_and_excludes_them_from_the_immutable_fingerprint(
    tmp_path: Path,
) -> None:
    path = write_config(tmp_path, ["GITLAB_TOKEN"])
    config = load_config(path)
    assert config.secrets == ("GITLAB_TOKEN",)
    fingerprint = config.immutable_fingerprint

    path = write_config(tmp_path, ["GITLAB_TOKEN", "API_KEY"])
    config = load_config(path)
    assert config.secrets == ("GITLAB_TOKEN", "API_KEY")
    assert config.immutable_fingerprint == fingerprint

    path.write_text(json.dumps({"name": "demo", "dirs": ["."], "secrets": ["bad name"]}))
    with pytest.raises(ConfigError):
        load_config(path)


def test_secret_cli_roundtrip_via_keyring(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    stored: dict[str, str] = {}
    monkeypatch.setattr("sandboxsh.cli.Runner", lambda: SecretToolRunner(stored))
    runner = CliRunner()

    result = runner.invoke(cli, ["secret", "set", "GITLAB_TOKEN"], input="glpat-cli\n")
    assert result.exit_code == 0, result.output
    # The value must never be echoed back.
    assert "glpat-cli" not in result.output
    assert stored == {"GITLAB_TOKEN": "glpat-cli"}
    # Setting GITLAB_TOKEN also installs the host glab-agent wrapper.
    wrapper = tmp_path / ".local/bin/glab-agent"
    assert wrapper.is_file()
    assert stat.S_IMODE(wrapper.stat().st_mode) == 0o700

    result = runner.invoke(cli, ["secret", "list"])
    assert result.exit_code == 0
    assert "GITLAB_TOKEN" in result.output
    # search output echoes the secret value; list must never surface it.
    assert "glpat-cli" not in result.output

    result = runner.invoke(cli, ["secret", "show", "GITLAB_TOKEN"])
    assert result.exit_code == 0
    assert result.output.strip() == "glpat-cli"

    result = runner.invoke(cli, ["secret", "delete", "GITLAB_TOKEN"])
    assert result.exit_code == 0
    assert stored == {}
    result = runner.invoke(cli, ["secret", "delete", "GITLAB_TOKEN"])
    assert result.exit_code != 0


def test_secret_set_rejects_invalid_name_and_empty_value(monkeypatch) -> None:
    monkeypatch.setattr("sandboxsh.cli.Runner", lambda: SecretToolRunner())
    runner = CliRunner()
    result = runner.invoke(cli, ["secret", "set", "bad name"], input="x\n")
    assert result.exit_code != 0
    result = runner.invoke(cli, ["secret", "set", "GITLAB_TOKEN"], input="\n")
    assert result.exit_code != 0


def test_secret_check_reports_declared_secrets(tmp_path: Path, monkeypatch) -> None:
    path = write_config(tmp_path, ["GITLAB_TOKEN"])
    stored: dict[str, str] = {}
    monkeypatch.setattr("sandboxsh.cli.Runner", lambda: SecretToolRunner(stored))
    runner = CliRunner()

    result = runner.invoke(cli, ["--config", str(path), "secret", "check"])
    assert result.exit_code != 0
    assert "missing GITLAB_TOKEN" in result.output

    stored["GITLAB_TOKEN"] = "glpat-test"
    result = runner.invoke(cli, ["--config", str(path), "secret", "check"])
    assert result.exit_code == 0, result.output
    assert "ok      GITLAB_TOKEN" in result.output


def make_incus(
    tmp_path: Path, secrets: list[str], stored: dict[str, str]
) -> tuple[Incus, KeyedRunner]:
    write_config(tmp_path, secrets)
    runner = KeyedRunner()
    tool = shutil.which("secret-tool") or "secret-tool"
    for name, value in stored.items():
        runner.respond(
            tool, "lookup", "service", "sandboxsh", "account", name,
            stdout=value,
        )
    return Incus(runner), runner


def test_sync_secrets_fails_closed_without_keyring_value(tmp_path: Path) -> None:
    incus, runner = make_incus(tmp_path, ["GITLAB_TOKEN"], {})
    config = load_config(tmp_path / ".sandboxsh.json")
    with pytest.raises(SandboxshError, match="secret set GITLAB_TOKEN"):
        incus.sync_secrets(config)
    assert runner.matching("exec") == []


def test_sync_secrets_pushes_values_via_stdin_and_installs_wrappers(tmp_path: Path) -> None:
    incus, runner = make_incus(tmp_path, ["GITLAB_TOKEN"], {"GITLAB_TOKEN": "glpat-secret-value"})
    config = load_config(tmp_path / ".sandboxsh.json")

    incus.sync_secrets(config)

    execs = runner.matching("exec", config.instance_name, "--")
    assert len(execs) == 2

    write_index = next(
        i
        for i, command in enumerate(runner.commands)
        if command[4:7] == ["exec", config.instance_name, "--"]
    )
    assert runner.kwargs[write_index]["input_text"] == "glpat-secret-value"
    for command in runner.commands:
        assert "glpat-secret-value" not in command
    assert runner.commands[write_index][-1] == "GITLAB_TOKEN"

    script = runner.kwargs[-1]["input_text"]
    assert "glpat-secret-value" not in script
    # Declared names travel as argv for pruning; values never do.
    assert runner.commands[-1][-1] == "GITLAB_TOKEN"
    # glab-agent + credential helper are installed; no login-shell export remains.
    assert f"install -m 0755 \"$tmp\" {GUEST_GLAB_AGENT}" in script
    assert f"install -m 0644 -o dev -g dev \"$tmp\" {GUEST_SECRETS_NOTE}" in script
    assert "glab-agent <glab args>" in script
    assert f"install -m 0755 \"$tmp\" {GITLAB_CREDENTIAL_HELPER}" in script
    assert "rm -f /etc/profile.d/sandboxsh-secrets.sh" in script
    assert 'GITLAB_HOST=gitlab.com GITLAB_TOKEN="$token" exec "$glab" "$@"' in script
    assert f'[ -r {GUEST_SECRETS_DIR}/GITLAB_TOKEN ]' in script
    assert_bash_ok(script)


def test_sync_secrets_uses_a_suffixed_gitlab_token_name(tmp_path: Path) -> None:
    incus, runner = make_incus(
        tmp_path, ["GITLAB_TOKEN_BPG"], {"GITLAB_TOKEN_BPG": "glpat-bpg-value"}
    )
    config = load_config(tmp_path / ".sandboxsh.json")

    incus.sync_secrets(config)

    assert runner.commands[0][-1] == "GITLAB_TOKEN_BPG"
    script = runner.kwargs[-1]["input_text"]
    assert "glpat-bpg-value" not in script
    assert f'token_file={GUEST_SECRETS_DIR}/GITLAB_TOKEN_BPG' in script
    assert f'[ -r {GUEST_SECRETS_DIR}/GITLAB_TOKEN_BPG ]' in script
    assert f"install -m 0755 \"$tmp\" {GUEST_GLAB_AGENT}" in script
    assert "want_gitlab=yes" in script
    assert_bash_ok(script)


def test_sync_agent_init_reruns_only_when_the_guest_script_exists(tmp_path: Path) -> None:
    incus, runner = make_incus(tmp_path, [], {})
    config = load_config(tmp_path / ".sandboxsh.json")

    # Guest has the script: probe succeeds (default Result), then agent-init runs.
    incus.sync_agent_init(config)
    ops = runner.matching("exec", config.instance_name, "--")
    assert ops == [
        ["exec", config.instance_name, "--", "test", "-x", "/usr/local/sbin/sandboxsh-agent-init"],
        ["exec", config.instance_name, "--", "/usr/local/sbin/sandboxsh-agent-init"],
    ]

    # Ancient image without the script: probe fails, nothing else runs.
    runner2 = KeyedRunner()
    runner2.respond("exec", config.instance_name, "--", "test", "-x", returncode=1)
    Incus(runner2).sync_agent_init(config)
    assert runner2.matching("exec") == [
        ["exec", config.instance_name, "--", "test", "-x", "/usr/local/sbin/sandboxsh-agent-init"]
    ]


def test_sync_secrets_prunes_and_removes_wrappers_when_undeclared(tmp_path: Path) -> None:
    incus, runner = make_incus(tmp_path, [], {})
    config = load_config(tmp_path / ".sandboxsh.json")

    incus.sync_secrets(config)

    assert len(runner.matching("exec", config.instance_name, "--")) == 1
    script = runner.kwargs[-1]["input_text"]
    assert f"rm -f {GUEST_GLAB_AGENT} {GITLAB_CREDENTIAL_HELPER}" in script
    assert "rm -f /etc/profile.d/sandboxsh-secrets.sh" in script
    assert f"rm -f {GUEST_SECRETS_NOTE}" in script
    assert "want_gitlab=no" in script
    # A dangling gitconfig entry pointing at the removed helper is unset.
    assert 'git config --global --unset "$key"' in script
    assert_bash_ok(script)
