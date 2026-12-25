#!/usr/bin/env bash
# Attach shared agent state when enabled and enforce YOLO settings in both modes.
set -euo pipefail

HOME_DEV=/home/dev

# The image seeds an agent's installed packages into the shared volume once per
# image build, recorded in a stamp beside them. Repeating the copy on every boot
# walks tens of thousands of pnpm files over virtiofs for nothing, and the lock
# the caller takes does not help: flock on that mount stays inside this VM,
# so two sandboxes starting at once both copy. The loser then sees
# "File exists" for entries cp had just found missing, which used to abort
# the whole boot. That race is benign because both runs write the same seed.
# GNU cp also reports a directory/non-directory collision despite --update=none.
# Keep the existing entry, such as a pnpm symlink in place of an image directory.
seed_agent_state() {
    seed="$1"
    target="$2"
    seed_id="$3"
    stamp="$target/.sandboxsh-seed"
    if [ ! -d "$seed" ]; then
        return 0
    fi
    if [ "$(cat "$stamp" 2>/dev/null || true)" = "$seed_id" ]; then
        return 0
    fi
    unexpected="$(LC_ALL=C cp -a --update=none "$seed/." "$target/" 2>&1 >/dev/null |
        grep -Ev ': File exists$|^cp: cannot overwrite non-directory .+ with directory .+$' || true)"
    if [ -n "$unexpected" ]; then
        printf '%s\n' "$unexpected" >&2
        return 1
    fi
    printf '%s\n' "$seed_id" > "$stamp"
    chown dev:dev "$stamp"
}

if mountpoint -q /agent-creds 2>/dev/null; then
    exec 9>/agent-creds/.sandboxsh-init.lock
    flock 9

    image_seed_id="$(cat /opt/sandboxsh/agent-seed/.seed-id 2>/dev/null || true)"
    for agent in claude pi vibe; do
        target="/agent-creds/$agent"
        install -d -m 0700 -o dev -g dev "$target"
        seed_agent_state "/opt/sandboxsh/agent-seed/$agent" "$target" "$image_seed_id"
        chown dev:dev "$target"
        rm -rf "$HOME_DEV/.$agent"
        ln -s "$target" "$HOME_DEV/.$agent"
    done
    chown -h dev:dev "$HOME_DEV/.claude" "$HOME_DEV/.pi" "$HOME_DEV/.vibe"
    settings=/agent-creds/claude/settings.json
    # CLAUDE_CONFIG_DIR points at the shared volume, so .claude.json lives there.
    claude_config=/agent-creds/claude/.claude.json
    mode=shared
else
    # No shared volume: keep agent logins/configuration on this VM's root disk,
    # but retain the exact same YOLO permission setup.
    for agent in claude pi vibe; do
        install -d -m 0700 -o dev -g dev "$HOME_DEV/.$agent"
    done
    settings="$HOME_DEV/.claude/settings.json"
    # Without the shared volume CLAUDE_CONFIG_DIR is unset, so Claude Code reads
    # its user configuration from the home directory instead.
    claude_config="$HOME_DEV/.claude.json"
    mode=project-local
fi

# Shared agent packages/logins do not make Unix sockets or machine identities
# shareable between separate VM kernels.
if [ -x /usr/local/sbin/sandboxsh-remote-pi-init ]; then
    /usr/local/sbin/sandboxsh-remote-pi-init
fi

# Explicit models also work when the experimental remote catalog is unavailable.
# Keep user entries, the selected default, and credentials untouched.
configure_vibe_models() {
    runuser -u dev -- "$HOME_DEV/.local/share/uv/tools/mistral-vibe/bin/python" - "$1" <<'VIBE_MODELS'
import json
import os
import sys
import tempfile
import tomllib
from pathlib import Path

path = Path(sys.argv[1]).resolve()
text = path.read_text() if path.exists() else ""
try:
    config = tomllib.loads(text)
except tomllib.TOMLDecodeError:
    print("sandboxsh: invalid Vibe config; model setup skipped", file=sys.stderr)
    sys.exit(0)
models = config.get("models", [])
if isinstance(models, dict):
    aliases = set(models)
else:
    aliases = {model.get("alias", model.get("name")) for model in models}
additions = []
entries = []
for name, label, images in (
    ("zai-glm-5-3", "Z.ai GLM 5.3", False),
    ("mistral-large-4", "Mistral Large 4", True),
):
    if name in aliases:
        continue
    heading = f"[models.{json.dumps(name)}]" if isinstance(models, dict) else "[[models]]"
    entry = {
        "name": name,
        "alias": name,
        "provider": "mistral",
        "display_name": label,
        "supports_images": images,
        "max_context_length": 1_048_576,
        "thinking": "high",
        "thinking_levels": ["low", "high", "max"],
    }
    entries.append(entry)
    additions.append(heading + "\n" + "\n".join(
        f"{key} = {json.dumps(value)}" for key, value in entry.items()
    ))
if additions:
    updated = text + "\n\n" + "\n\n".join(additions) + "\n"
    try:
        tomllib.loads(updated)
    except tomllib.TOMLDecodeError:
        # Inline tables and explicit arrays cannot be extended with TOML headers.
        # Vibe bundles its own TOML writer for these less common representations.
        import tomli_w

        if isinstance(models, dict):
            models.update({entry["alias"]: entry for entry in entries})
        else:
            models.extend(entries)
        config["models"] = models
        updated = tomli_w.dumps(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as target:
        target.write(updated)
    os.replace(target.name, path)
VIBE_MODELS
}
configure_vibe_models "$HOME_DEV/.vibe/config.toml"

# Pi's package source syntax remains npm:<name>, but npmCommand selects pnpm for
# registry lookups and installs. Enforce it at boot so an existing shared
# configuration also picks up the image's package-manager policy.
configure_pi_package_manager() {
    local pi_settings="$1"
    local pi_existing='{}'
    local pi_tmp
    install -d -m 0700 -o dev -g dev "$(dirname "$pi_settings")"
    if [ -f "$pi_settings" ] && jq empty "$pi_settings" >/dev/null 2>&1; then
        pi_existing="$(cat "$pi_settings")"
    fi
    pi_tmp="$(mktemp)"
    printf '%s' "$pi_existing" | jq '.npmCommand=["pnpm"]' > "$pi_tmp"
    install -m 0600 -o dev -g dev "$pi_tmp" "$pi_settings"
    rm -f "$pi_tmp"
}
configure_pi_package_manager "$HOME_DEV/.pi/agent/settings.json"

# Use Pi's native Mistral provider, including its tool-call and thinking support.
# Keep the startup model and explicit user tuning; only fill missing defaults.
configure_pi_mistral() {
    local pi_settings
    local pi_tmp
    pi_settings="$(readlink -m -- "$1")"
    [ -f "$pi_settings" ] || return 0
    jq empty "$pi_settings" >/dev/null 2>&1 || return 0
    pi_tmp="$(mktemp)"
    # Reserve each model's maximum output before compaction.
    jq '
        {
            "mistral/mistral-large-4": 262144,
            "mistral/mistral-5-flash": 256000,
            "mistral/mistral-5-nano": 256000
        } as $reserves
        | reduce ($reserves | keys_unsorted[]) as $model (.;
            .modelThinkingLevels[$model] //= "high"
            | .compaction.modelOverrides[$model].reserveTokens //= $reserves[$model]
            | if (.enabledModels | type) == "array" and (.enabledModels | length) > 0
                and all(.enabledModels[] | strings; split(":")[0] != $model)
              then .enabledModels += [$model] else . end)' "$pi_settings" > "$pi_tmp"
    install -m 0600 -o dev -g dev "$pi_tmp" "$pi_settings"
    rm -f "$pi_tmp"
}
configure_pi_mistral "$HOME_DEV/.pi/agent/settings.json"

# Route the native provider to the EU API without replacing models or auth.
configure_pi_mistral_endpoint() {
    local pi_models
    local pi_existing='{}'
    local pi_tmp
    pi_models="$(readlink -m -- "$1")"
    if [ -f "$pi_models" ]; then
        if ! jq -e 'type == "object"' "$pi_models" >/dev/null 2>&1; then
            printf 'sandboxsh: invalid Pi models.json; EU endpoint setup skipped\n' >&2
            return 0
        fi
        pi_existing="$(cat "$pi_models")"
    fi
    install -d -m 0700 -o dev -g dev "$(dirname "$pi_models")"
    pi_tmp="$(mktemp)"
    # Native Mistral appends v1/chat/completions; OpenAI-compatible configs do not.
    printf '%s' "$pi_existing" | jq --arg root 'https://api.eu.mistral.ai' '
        def endpoint($api):
            $root + (if $api == "openai-completions" then "/v1" else "" end);
        .providers.mistral.api as $api
        | .providers.mistral.baseUrl = endpoint($api)
        | if .providers.mistral.models then .providers.mistral.models |= map(
            if has("baseUrl") then .baseUrl = endpoint(.api // $api) else . end)
          else . end' > "$pi_tmp"
    install -m 0600 -o dev -g dev "$pi_tmp" "$pi_models"
    rm -f "$pi_tmp"
}
configure_pi_mistral_endpoint "$HOME_DEV/.pi/agent/models.json"

# The EU Mistral endpoint is served from the same edge IPs as api.mistral.ai
# (its certificate covers api.eu.mistral.ai), but guest-side DNS often returns
# only AAAA for it, so the host's ACL snapshot and pin block can miss it and
# Pi's EU baseUrl then stalls on a dropped connect. Alias it to the pinned
# api.mistral.ai addresses. Best effort only: the NIC ACL is the enforcement
# boundary, and once the host resolves the EU name the alias is skipped.
pin_mistral_eu_alias() {
    grep -q 'api\.eu\.mistral\.ai' /etc/hosts && return 0
    local ips
    ips="$(awk '$2 == "api.mistral.ai" {print $1}' /etc/hosts | sort -u | tr '\n' ' ')"
    [ -n "$ips" ] || return 0
    {
        printf '# sandboxsh: api.eu.mistral.ai vhost on the allowlisted api.mistral.ai edge\n'
        for ip in $ips; do printf '%s api.eu.mistral.ai\n' "$ip"; done
    } >> /etc/hosts
}
pin_mistral_eu_alias

# Seeding preserves old settings, so register the new image package separately.
# Keep explicit versions and filters; boot never installs from the network.
configure_pi_seeded_package() {
    local pi_settings="$1"
    local package_dir="$2"
    local package_source="$3"
    local pi_tmp
    [ -f "$package_dir/package.json" ] || return 0
    pi_tmp="$(mktemp)"
    jq --arg source "$package_source" 'if any(.packages[]?;
            (if type == "string" then . else .source end)
            | . == $source or startswith($source + "@"))
        then . else .packages = ((.packages // []) + [$source]) end' \
        "$pi_settings" > "$pi_tmp"
    install -m 0600 -o dev -g dev "$pi_tmp" "$pi_settings"
    rm -f "$pi_tmp"
}
configure_pi_seeded_package "$HOME_DEV/.pi/agent/settings.json" \
    "$HOME_DEV/.pi/agent/npm/node_modules/remote-pi" "npm:remote-pi"
configure_pi_seeded_package "$HOME_DEV/.pi/agent/settings.json" \
    "$HOME_DEV/.pi/agent/npm/node_modules/@janvitos/pi-better-prompt" "npm:@janvitos/pi-better-prompt"

# Exclude only sideshow's duplicate skill, retaining launch-video and extensions.
# Handle pinned sources and existing resource filters without resetting them.
configure_pi_package_filters() {
    local pi_settings
    pi_settings="$(readlink -m -- "$1")"
    local pi_tmp
    [ -f "$pi_settings" ] || return 0
    jq empty "$pi_settings" >/dev/null 2>&1 || return 0
    pi_tmp="$(mktemp)"
    jq 'if .packages then .packages |= map(
            (if type == "string" then . else .source end) as $source
            | if $source == "npm:sideshow" or ($source | startswith("npm:sideshow@"))
              then (if type == "string" then {source: .} else . end)
                | if .skills == [] then .
                  else .skills = (((.skills // ["skills/**"])
                    | map(select(. != "!skills/sideshow/**"))) + ["!skills/sideshow/**"])
                  end
              else . end)
        else . end' "$pi_settings" > "$pi_tmp"
    install -m 0600 -o dev -g dev "$pi_tmp" "$pi_settings"
    rm -f "$pi_tmp"
}
configure_pi_package_filters "$HOME_DEV/.pi/agent/settings.json"

# Compatibility for upstream packages still declaring Pi's runtime as bundled
# dependencies. Pi supplies these modules; do not install or update at boot.
configure_pi_extension_peers() {
    local modules="$1"
    local package manifest temporary
    for package in remote-pi pi-codex-status; do
        manifest="$modules/$package/package.json"
        [ -f "$manifest" ] || continue
        manifest="$(readlink -f -- "$manifest")"
        temporary="$(mktemp)"
        jq '
            ["@earendil-works/pi-agent-core", "@earendil-works/pi-ai",
             "@earendil-works/pi-coding-agent", "@earendil-works/pi-tui",
             "@mariozechner/pi-agent-core", "@mariozechner/pi-ai",
             "@mariozechner/pi-coding-agent", "@mariozechner/pi-tui",
             "@sinclair/typebox", "typebox"] as $host
            | reduce $host[] as $name (.;
                if (.dependencies // {} | has($name))
                then del(.dependencies[$name]) | .peerDependencies[$name] = "*"
                else . end)' "$manifest" > "$temporary"
        if ! cmp -s "$temporary" "$manifest"; then
            install -m 0644 -o dev -g dev "$temporary" "$manifest"
        fi
        rm -f "$temporary"
    done
}
configure_pi_extension_peers "$HOME_DEV/.pi/agent/npm/node_modules"

# pnpm 12 fails an install whose dependencies carry unreviewed build scripts,
# and pi's extensions do (pi-subagents pulls in esbuild). npm, pi's default,
# runs such scripts unasked; keep that for pi's extension tree only, so a
# project's own pnpm build policy is untouched. pnpm rewrites this file itself
# and keeps the key, but a shared volume seeded by an older image lacks it.
configure_pi_build_scripts() {
    local workspace="$1"
    local tmp
    install -d -m 0755 -o dev -g dev "$(dirname "$workspace")"
    tmp="$(mktemp)"
    if [ -f "$workspace" ]; then
        grep -v '^dangerouslyAllowAllBuilds:' "$workspace" > "$tmp" || true
    fi
    printf 'dangerouslyAllowAllBuilds: true\n' >> "$tmp"
    install -m 0644 -o dev -g dev "$tmp" "$workspace"
    rm -f "$tmp"
}
configure_pi_build_scripts "$HOME_DEV/.pi/agent/npm/pnpm-workspace.yaml"

# Keep Pi's default footer and other extensions' statuses. Install at boot so
# both shared agent state and project-local state receive the token display.
configure_pi_context_status() {
    local extensions="$1"
    local tmp
    install -d -m 0755 -o dev -g dev "$extensions"
    tmp="$(mktemp)"
    cat > "$tmp" <<'PI_CONTEXT'
export default function (pi) {
    const update = (_event, ctx) => {
        if (!ctx.hasUI) return;
        const usage = ctx.getContextUsage();
        const tokens = usage?.tokens == null ? "?" : usage.tokens.toLocaleString("en-US");
        ctx.ui.setStatus(
            "sandboxsh-context",
            usage ? `ctx ${tokens}/${usage.contextWindow.toLocaleString("en-US")} tokens` : undefined,
        );
    };
    pi.on("session_start", update);
    pi.on("session_switch", update);
    pi.on("session_fork", update);
    pi.on("session_tree", update);
    pi.on("session_compact", update);
    pi.on("model_select", update);
    pi.on("message_end", update);
    pi.on("agent_end", update);
}
PI_CONTEXT
    install -m 0644 -o dev -g dev "$tmp" "$extensions/sandboxsh-context.js"
    rm -f "$tmp"
}
configure_pi_context_status "$HOME_DEV/.pi/agent/extensions"

# Refresh the model-gated prompt at boot, including already-seeded shared state.
# Keep the legacy hook's filename so upgrading replaces it rather than loading two.
configure_pi_gpt_system() {
    local extensions="$1"
    local source_dir="$2"
    install -d -m 0755 -o dev -g dev "$extensions"
    install -m 0644 -o dev -g dev "$source_dir/gpt-system-prompt.md" \
        "$extensions/gpt-system-prompt.md"
    install -m 0644 -o dev -g dev "$source_dir/gpt-system-indicator.js" \
        "$extensions/gpt-system-indicator.ts"
}
configure_pi_gpt_system "$HOME_DEV/.pi/agent/extensions" /opt/sandboxsh/pi
install -m 0644 -o dev -g dev /opt/sandboxsh/pi/sandboxsh-voxtral.js \
    "$HOME_DEV/.pi/agent/extensions/"
# Upgrade the legacy footer in place, keeping a backup only if the file changed.
install -C --backup=numbered -m 0644 -o dev -g dev /opt/sandboxsh/pi/session-summary.js \
    "$HOME_DEV/.pi/agent/extensions/session-summary.ts"

# Use Pi's own registry, including models.json, to resolve exact model keys and
# context sizes. This command only writes settings; it never makes a model call.
configure_pi_gpt_compaction() {
    runuser -u dev -- env PI_CODING_AGENT_DIR="$HOME_DEV/.pi/agent" \
        "$HOME_DEV/.local/bin/pi" --offline --no-session --no-approve \
        --no-extensions --no-skills --no-prompt-templates --no-themes \
        --no-context-files --no-mcp \
        --extension "$HOME_DEV/.pi/agent/extensions/gpt-system-indicator.ts" \
        --print /gpt-compaction
}
configure_pi_gpt_compaction

# The status line lives next to settings.json: in shared mode both are on the
# shared volume, so every sandbox sees the same script at the same path.
statusline="$(dirname "$settings")/statusline.sh"
tmp="$(mktemp)"
cat > "$tmp" <<'STATUSLINE'
#!/bin/sh
# Claude Code status line: model, workspace, context, and plan-limit usage.
input=$(cat)
field() { printf '%s' "$input" | jq -r "$1"; }
model=$(field '.model.display_name // "Claude"')
current_dir=$(field '.workspace.current_dir // "."')
branch=$(git -C "$current_dir" branch --show-current 2>/dev/null || true)
pct=$(field '.context_window.used_percentage // empty' | cut -d. -f1)
used=$(field '.context_window.total_input_tokens // empty')
size=$(field '.context_window.context_window_size // empty')
five_hour_pct=$(field '.rate_limits.five_hour.used_percentage // empty' | cut -d. -f1)
week_pct=$(field '.rate_limits.seven_day.used_percentage // empty' | cut -d. -f1)
line="[$model] $(basename "$current_dir")"
[ -n "$branch" ] && line="$line ($branch)"
if [ -n "$pct" ]; then
    ctx="ctx ${pct}%"
    [ -n "$used" ] && [ -n "$size" ] && ctx="$ctx ($((used / 1000))k/$((size / 1000))k)"
    line="$line | $ctx"
fi
[ -n "$five_hour_pct" ] && line="$line | 5h ${five_hour_pct}%"
[ -n "$week_pct" ] && line="$line | week ${week_pct}%"
printf '%s\n' "$line"
STATUSLINE
install -m 0755 -o dev -g dev "$tmp" "$statusline"

# Claude's in-tool sandbox and permission prompts are intentionally disabled:
# the hardware VM and host-enforced network ACL are the security boundary.
# Remove legacy compaction overrides so Claude uses its model's full context.
# The status line is a default, not policy: an existing statusLine wins.
existing='{}'
if [ -f "$settings" ] && jq empty "$settings" >/dev/null 2>&1; then
    existing="$(cat "$settings")"
fi
printf '%s' "$existing" | jq --arg statusline "$statusline" '
    .sandbox={"enabled":false,"failIfUnavailable":false}
    | .permissions.defaultMode="bypassPermissions"
    | del(.autoCompactEnabled, .autoCompactWindow)
    | .statusLine //= {"type":"command","command":$statusline}' > "$tmp"
install -m 0600 -o dev -g dev "$tmp" "$settings"
rm -f "$tmp"
runuser -u dev -- /opt/sandboxsh/comments/inline-comments-init.sh

# Chrome DevTools MCP gives Claude Code a real browser to drive and inspect.
# Chrome runs headless because the VM has no display, and each server gets an
# isolated profile so several agents in one VM do not collide on a single Chrome
# user-data directory. Google's telemetry and update checks are off: the ACL
# blocks those endpoints anyway, and waiting on them only costs startup time.
# MCP servers are configured in .claude.json -- settings.json ignores them --
# and an entry configured inside the sandbox keeps priority.
register_chrome_devtools_mcp() {
    mcp_config="$1"
    command -v chrome-devtools-mcp >/dev/null 2>&1 || return 0
    command -v google-chrome >/dev/null 2>&1 || return 0
    mcp_existing='{}'
    if [ -f "$mcp_config" ] && jq empty "$mcp_config" >/dev/null 2>&1; then
        mcp_existing="$(cat "$mcp_config")"
    fi
    mcp_tmp="$(mktemp)"
    printf '%s' "$mcp_existing" | jq '
        .mcpServers["chrome-devtools"] //= {
            "command": "chrome-devtools-mcp",
            "args": [
                "--headless",
                "--isolated",
                "--no-usage-statistics",
                "--no-performance-crux"
            ],
            "env": {"CHROME_DEVTOOLS_MCP_NO_UPDATE_CHECKS": "1"}
        }' > "$mcp_tmp"
    install -m 0600 -o dev -g dev "$mcp_tmp" "$mcp_config"
    rm -f "$mcp_tmp"
}
register_chrome_devtools_mcp "$claude_config"

# Playwright MCP is the second browser: it drives Playwright's own Chromium
# through accessibility snapshots rather than the DevTools protocol, which suits
# filling forms and walking end-to-end flows, and it is the same engine a
# project's Playwright tests use. Headless and isolated for the reasons above.
register_playwright_mcp() {
    mcp_config="$1"
    command -v playwright-mcp >/dev/null 2>&1 || return 0
    mcp_existing='{}'
    if [ -f "$mcp_config" ] && jq empty "$mcp_config" >/dev/null 2>&1; then
        mcp_existing="$(cat "$mcp_config")"
    fi
    mcp_tmp="$(mktemp)"
    printf '%s' "$mcp_existing" | jq '
        .mcpServers["playwright"] //= {
            "command": "playwright-mcp",
            "args": ["--headless", "--isolated"]
        }' > "$mcp_tmp"
    install -m 0600 -o dev -g dev "$mcp_tmp" "$mcp_config"
    rm -f "$mcp_tmp"
}
register_playwright_mcp "$claude_config"

# Skills are linked into each agent's skill location, one symlink per skill:
# ~/.claude/skills for Claude Code, ~/.agents/skills (the cross-agent standard
# directory pi reads), and ~/.vibe/skills for Mistral Vibe. In shared mode the
# .claude/.vibe paths are symlinks onto /agent-creds, so the links land on the
# shared volume. Two roots hold <source>/<skill>/ trees: the host's skills,
# mounted read-only at VM creation, and the ones baked into the image. An
# existing real directory (a skill installed inside a sandbox) keeps priority,
# then the host, then the image; on a name collision within one root the
# alphabetically first source wins.
host_skills=/opt/sandboxsh/host-skills
image_skills=/opt/sandboxsh/image-skills
clean_skill_links() {
    target_dir="$1"
    shift
    install -d -m 0755 -o dev -g dev "$target_dir"
    for link in "$target_dir"/*; do
        [ -L "$link" ] || continue
        link_target="$(readlink "$link")"
        for root in "$@"; do
            case "$link_target" in
                "$root"/*)
                    [ -e "$link" ] || rm -f "$link"
                    break
                    ;;
            esac
        done
    done
}
link_skills() {
    root="$1"
    target_dir="$2"
    install -d -m 0755 -o dev -g dev "$target_dir"
    for skill in "$root"/*/*/; do
        [ -d "$skill" ] || continue
        name="$(basename "$skill")"
        target="$target_dir/$name"
        if [ -e "$target" ] || [ -L "$target" ]; then
            continue
        fi
        ln -sn "${skill%/}" "$target"
        chown -h dev:dev "$target"
    done
}
for skills_dir in "$HOME_DEV/.claude/skills" "$HOME_DEV/.agents/skills" "$HOME_DEV/.vibe/skills"; do
    clean_skill_links "$skills_dir" "$host_skills" "$image_skills"
    link_skills "$host_skills" "$skills_dir"
    link_skills "$image_skills" "$skills_dir"
done

# Pi and pi-impeccable both discover ~/.agents/skills. Repoint only legacy
# symlinks; leave real skill directories and the old Claude skill untouched.
configure_pi_skill_links() {
    local home="$1"
    local canonical="$home/.agents/skills/impeccable"
    local legacy="$home/.pi/agent/skills/impeccable"
    [ -f "$canonical/SKILL.md" ] || return 0
    [ -L "$legacy" ] || return 0
    [ "$legacy/SKILL.md" -ef "$canonical/SKILL.md" ] && return 0
    ln -sfn "$canonical" "$legacy"
    chown -h dev:dev "$legacy"
}
configure_pi_skill_links "$HOME_DEV"

# The host's user-level AGENTS.md is shared read-only under the same reasoning,
# so agents in the VM follow the same rules as on the host. Pi and other agents
# read ~/.agents/AGENTS.md, Claude Code reads ~/.claude/CLAUDE.md; both become
# symlinks onto the read-only mount. A real file written inside the sandbox
# keeps priority, and a link left behind by a removed host file is cleaned up.
host_instructions=/opt/sandboxsh/host-instructions/AGENTS.md
link_host_instructions() {
    target="$1"
    if [ -L "$target" ]; then
        case "$(readlink "$target")" in
            "$host_instructions") [ -e "$target" ] || rm -f "$target" ;;
        esac
    fi
    [ -f "$host_instructions" ] || return 0
    if [ -e "$target" ] && [ ! -L "$target" ]; then
        return 0
    fi
    ln -sfn "$host_instructions" "$target"
    chown -h dev:dev "$target"
}
link_host_instructions "$HOME_DEV/.agents/AGENTS.md"
link_host_instructions "$HOME_DEV/.claude/CLAUDE.md"

echo "sandboxsh: $mode agent configuration initialized."
