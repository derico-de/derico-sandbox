#!/usr/bin/env bash
set -euo pipefail

source_dir=/opt/sandboxsh/comments
extensions="$HOME/.pi/agent/extensions"
settings="$HOME/.claude/settings.json"
mkdir -p "$extensions" "$(dirname "$settings")"

extension=sandboxsh-inline-comments.js
if ! cmp -s "$source_dir/$extension" "$extensions/$extension"; then
    tmp=$(mktemp "$extensions/.sandboxsh.XXXXXXXX")
    install -m 0644 "$source_dir/$extension" "$tmp"
    mv -fT "$tmp" "$extensions/$extension"
fi

existing='{}'
if [ -s "$settings" ]; then
    existing=$(cat "$settings")
fi
tmp=$(mktemp "$(dirname "$settings")/.sandboxsh.XXXXXXXX")
trap 'rm -f -- "$tmp"' EXIT
jq -e --arg command "$source_dir/inline-comments.py" '
    def register($event; $filter):
        if any(.hooks[$event][]?; .matcher == $filter.matcher and any(.hooks[]?; .command == $command)) then .
        else .hooks[$event] += [$filter + {hooks: [{type: "command", command: $command, timeout: 30}]}]
        end;
    register("PreToolUse"; {matcher: "^(Write|Edit|MultiEdit)$"})
    | register("PreToolUse"; {matcher: "^Bash$"})
    | register("PostToolUse"; {matcher: "^Bash$"})
    | register("PostToolUseFailure"; {matcher: "^Bash$"})
    | register("UserPromptSubmit"; {})
    | register("Stop"; {})
' <<< "$existing" > "$tmp"
if ! cmp -s "$tmp" "$settings"; then
    mv -fT "$tmp" "$settings"
fi
