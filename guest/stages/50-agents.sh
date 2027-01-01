#!/usr/bin/env bash
# Stage 50: the sideshow CLI, image skills, and the agents and Python tooling
# installed as the developer.
set -euo pipefail

export NODE_OPTIONS=--dns-result-order=ipv4first

# Keep image-wide packages outside root's home while exposing their command
# shims through /usr/local/bin. Runtime installs by dev use its own PNPM_HOME.
pnpm_global() {
    PNPM_HOME=/usr/local PATH="/usr/local/bin:$PATH" \
        pnpm --global-dir /opt/pnpm/global --store-dir /opt/pnpm/store \
        add --global "$@"
}

# sideshow publishes HTML, diffs, and diagrams to a live surface the user watches
# in a browser. pi drives it through the extension installed below (its skill is
# filtered out, see agent-init); every other agent needs the CLI, so install it
# globally and put `sideshow` on PATH. Which
# surface it talks to is per-user, not per-image: the CLI reads SIDESHOW_URL
# (and SIDESHOW_TOKEN for a deployed instance) at call time, and reaching a
# surface outside the VM needs that host in `firewall.allow`.
pnpm_global sideshow
sideshow --version

# Agent skills baked into the image. The host's own skills are mounted read-only
# at VM creation, but a host that keeps none still gets these. From the pstack
# plugin: `unslop` strips the tells that mark text as model-written, and `bro`
# restates the last message without jargon. Each is a single self-contained
# SKILL.md tracked at main rather than pinned, like the global packages above. The
# layout mirrors the host mount -- <source>/<skill>/ -- so agent-init links both
# roots with one function, and a skill of the same name from the host or from
# inside a sandbox keeps priority. The grep is the build-time smoke test: a 404
# body or a renamed skill fails the build here.
pstack_raw=https://raw.githubusercontent.com/cursor/plugins/main/pstack/skills
for skill in unslop bro; do
    install -d -m 0755 "/opt/sandboxsh/image-skills/pstack/$skill"
    curl -fsSL "$pstack_raw/$skill/SKILL.md" \
        -o "/opt/sandboxsh/image-skills/pstack/$skill/SKILL.md"
    grep -qx "name: $skill" "/opt/sandboxsh/image-skills/pstack/$skill/SKILL.md"
done

# ECC's ui-demo records polished Playwright walkthroughs. Fetch it like the
# pstack skills, but make it explicit-only in both Claude Code and Pi so the
# model cannot start a recording without the user invoking the skill.
install_ui_demo_skill() {
    local url="$1"
    local destination="$2"
    install -d -m 0755 "$(dirname "$destination")"
    curl -fsSL "$url" -o "$destination"
    grep -qx "name: ui-demo" "$destination"
    if grep -q '^disable-model-invocation:' "$destination"; then
        sed -i 's/^disable-model-invocation:.*/disable-model-invocation: true/' "$destination"
    else
        sed -i '/^name: ui-demo$/a disable-model-invocation: true' "$destination"
    fi
    grep -qx "disable-model-invocation: true" "$destination"
}
install_ui_demo_skill \
    https://raw.githubusercontent.com/affaan-m/ECC/main/skills/ui-demo/SKILL.md \
    /opt/sandboxsh/image-skills/ecc/ui-demo/SKILL.md

# glab (GitLab CLI), so boxes can drive GitLab through the glab-agent wrapper
# that loads GITLAB_TOKEN only when glab runs. Releases are served from
# gitlab.com, which the builder ACL allowlists like any source-control host.
GLAB_VERSION=1.53.0
GLAB_ARCH="$(dpkg --print-architecture)"
case "$GLAB_ARCH" in
    amd64) GLAB_ARCH=x86_64 ;;
    arm64) GLAB_ARCH=arm64 ;;
esac
glab_tmp="$(mktemp -d)"
curl -fsSL "https://gitlab.com/gitlab-org/glab/-/releases/v${GLAB_VERSION}/downloads/glab_${GLAB_VERSION}_Linux_${GLAB_ARCH}.tar.gz" \
    -o "$glab_tmp/glab.tar.gz"
tar -xzf "$glab_tmp/glab.tar.gz" -C "$glab_tmp"
install -m 0755 "$(find "$glab_tmp" -type f -name glab -perm -u+x | head -n 1)" /usr/local/bin/glab
rm -rf "$glab_tmp"
glab --version

# Agent and Python tooling is installed as the non-root developer.
runuser -u dev -- bash -lc '
set -euo pipefail
# runuser preserves the root caller working directory. Corepack searches it
# for package.json before launching pnpm, which the unprivileged user cannot read.
cd "$HOME"
mkdir -p "$HOME/.local/bin"
export PATH="$HOME/.local/bin:$PATH"
curl -LsSf https://astral.sh/uv/0.13.4/install.sh -o /tmp/uv-install.sh
sh /tmp/uv-install.sh
rm -f /tmp/uv-install.sh
# Keep standalone pip off the externally managed Debian Python installation.
uv tool install "pip==26.2.2" --with "certifi==2026.10.19"
uv tool install "sigstore==4.5.1" --with "certifi==2026.10.19"
curl -fsSL https://raw.githubusercontent.com/prefix-dev/pixi/v0.82.1/install/install.sh \
    -o /tmp/pixi-install.sh
PIXI_VERSION=0.82.1 PIXI_BIN_DIR="$HOME/.local/bin" PIXI_NO_PATH_UPDATE=1 \
    sh /tmp/pixi-install.sh
rm -f /tmp/pixi-install.sh
uv --version
pip --version
pip3 --version
sigstore --version
pixi --version
curl -fsSL https://claude.ai/install.sh | bash
curl -fsSL https://pi.dev/install.sh | sh
mkdir -p "$HOME/.pi/agent"
cat > "$HOME/.pi/agent/settings.json" <<PI_SETTINGS
{"npmCommand":["pnpm"]}
PI_SETTINGS
# Check the bundled catalog without credentials or a network refresh.
mistral_models="$(MISTRAL_API_KEY=offline-check pi --offline --no-extensions --list-models mistral)"
for model in mistral-5-flash mistral-5-nano; do
    grep -E "^mistral[[:space:]]+$model[[:space:]]" <<< "$mistral_models"
done
# pnpm 12 refuses an install whose dependencies carry unreviewed build scripts,
# and the extensions below pull in esbuild and protobufjs. npm, which pi would
# use by default, runs such scripts unasked; keep that for the extension tree
# only, so a project keeps its own pnpm build policy. agent-init enforces the
# same key at boot for a shared volume seeded by an older image.
mkdir -p "$HOME/.pi/agent/npm"
cat > "$HOME/.pi/agent/npm/pnpm-workspace.yaml" <<PI_WORKSPACE
dangerouslyAllowAllBuilds: true
PI_WORKSPACE
"$HOME/.local/bin/uv" tool install --upgrade --python 3.12 "mistral-vibe>=3.0.4"
vibe --version
"$HOME/.local/bin/uv" tool install ruff
"$HOME/.local/bin/uv" tool install pytest
"$HOME/.local/bin/uv" tool install tox --with tox-uv
"$HOME/.local/bin/uv" tool install invoke --with tomlkit
"$HOME/.local/bin/uv" tool install "plonecli>=7.0.0b14"
# Older runners require pi-agent-core/node and chord, removed from current Pi.
pi install npm:pi-subagents@^0.86.0
pi install npm:remote-pi
pi install npm:@janvitos/pi-better-prompt
pi install npm:pi-impeccable
pi install npm:sideshow
pi install npm:@narumitw/pi-firecrawl
pi install npm:pi-codex-status
'
