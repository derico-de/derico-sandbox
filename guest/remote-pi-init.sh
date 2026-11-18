#!/usr/bin/env bash
# Keep remote-pi's machine identity and IPC on this VM's disk, not virtiofs.
set -euo pipefail

configure_remote_pi_state() {
    local state="$1" remote="$2" gateway_config="$3" temporary
    install -d -m 0700 -o dev -g dev "$state" "$remote"
    if mountpoint -q "$remote"; then
        if ! [ "$state" -ef "$remote" ]; then
            echo "sandboxsh: refusing to replace a foreign remote-pi mount" >&2
            return 1
        fi
    else
        # Preserve preferences, never the shared machine identity, pairing or IPC.
        if [ ! -f "$state/config.json" ] && [ -f "$remote/config.json" ]; then
            install -m 0600 -o dev -g dev "$remote/config.json" "$state/config.json"
        fi
        mount --bind "$state" "$remote"
    fi
    if [ -f "$gateway_config" ]; then
        temporary="$(mktemp "$state/config.XXXXXX")"
        if ! jq -e -s '
            if (.[0] | type) != "object" or (.[1] | type) != "object"
                or (.[1].relay | type) != "string"
                or (.[1].relay | test("^https?://") | not)
            then error("invalid remote-pi gateway configuration")
            else .[0] + {relay: .[1].relay} end' \
            <(if [ -f "$state/config.json" ]; then cat "$state/config.json"; else echo '{}'; fi) \
            "$gateway_config" > "$temporary"; then
            rm -f "$temporary"
            return 1
        fi
        chown dev:dev "$temporary"
        chmod 0600 "$temporary"
        mv "$temporary" "$state/config.json"
    fi
}

configure_remote_pi_service() {
    local unit="$1" temporary
    temporary="$(mktemp)"
    cat > "$temporary" <<'UNIT'
[Unit]
Description=VM-local remote-pi identity and IPC
After=local-fs.target
RequiresMountsFor=/home/dev/.pi
ConditionPathIsDirectory=/home/dev/.pi

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/sandboxsh-remote-pi-init

[Install]
WantedBy=multi-user.target
UNIT
    if ! cmp -s "$temporary" "$unit"; then
        install -m 0644 "$temporary" "$unit"
        systemctl daemon-reload
    fi
    rm -f "$temporary"
    systemctl enable sandboxsh-remote-pi.service >/dev/null
}

# Entrypoint
configure_remote_pi_service /etc/systemd/system/sandboxsh-remote-pi.service
if [ "${1:-}" != "--install-service" ]; then
    configure_remote_pi_state /home/dev/.local/state/sandboxsh/remote-pi \
        /home/dev/.pi/remote /etc/sandboxsh/remote-pi.json
fi
