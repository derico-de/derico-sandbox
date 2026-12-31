#!/usr/bin/env bash
# Sandboxsh mounts the host's skills read-only in each sandbox.
set -euo pipefail

source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/skills"
skills="${1:-$HOME/.agents/skills}"
for skill in handoff2share load-shared-asset; do
    install -D -C --backup=numbered -m 0644 -- "$source_dir/$skill/SKILL.md" "$skills/$skill/SKILL.md"
done
if [ ! -f "$skills/handoff/SKILL.md" ]; then
    printf 'Warning: handoff2share needs the handoff skill in %s/handoff.\n' "$skills" >&2
fi
printf 'Installed handoff2share and load-shared-asset in %s.\n' "$skills"
printf 'Run sandboxsh up in each project to link them into its sandbox.\n'
