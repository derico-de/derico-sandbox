#!/usr/bin/env bash
# Use the same entry point as the old footer, not two competing summarizers.
set -euo pipefail

source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/guest"
agent_dir="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}"
extensions="$agent_dir/extensions"
mkdir -p -- "$extensions"
install -C --backup=numbered -m 0644 -- "$source_dir/session-summary.js" "$extensions/session-summary.ts"
printf 'Installed sticky Pi session titles in %s. Run /reload in existing Pi sessions.\n' "$extensions"
