#!/usr/bin/env bash
# Install the Sandboxsh Voxtral extension for host Pi sessions.
set -euo pipefail

source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/guest"
agent_dir="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}"
extensions="$agent_dir/extensions"
mkdir -p -- "$extensions"
cp -- "$source_dir/sandboxsh-voxtral.js" "$extensions/sandboxsh-voxtral.js"
printf 'Installed /transcribe in %s. Run /reload in existing Pi sessions.\n' "$extensions"
