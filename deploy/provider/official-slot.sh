#!/bin/sh
# Provision one RAM-only official client and two host-local Unix socket relays.
set -eu
case "${1-}" in 1|2|3|4|5) slot=$1 ;; *) exit 2 ;; esac
name=wayvia-official-slot-$slot
state=/run/wayvia-official-clients/$slot
# The image, vendor binary name and working directory come from the inventory via
# `fleet boot`; this script never embeds them.
brand=${WAYVIA_OFFICIAL_BRAND:?}
work=${WAYVIA_OFFICIAL_WORK:?}
image=${WAYVIA_OFFICIAL_IMAGE:?}
test "$(stat -f -c %T /run)" = tmpfs
install -d -m 0700 /run/wayvia-official-clients "$state"
install -d -m 0755 /run/wayvia-route-relays
if ! docker inspect "$name" >/dev/null 2>&1; then
    docker run -d --name "$name" --label org.wayvia.official-slot="$slot" \
        --network bridge --read-only --cap-drop ALL --security-opt no-new-privileges \
        --memory 112m --memory-swap 112m --oom-score-adj 500 --pids-limit 96 --cpus 0.4 --ulimit core=0:0 \
        --tmpfs /tmp:rw,nosuid,nodev,noexec,size=24m,mode=1777 \
        --tmpfs "/etc/$brand:rw,nosuid,nodev,noexec,size=1m,mode=0700" \
        --mount "type=bind,src=$state,dst=$work" "$image" /bin/sh -ec \
        "umask 077; exec /usr/bin/$brand -apex-openwrt -d $work" >/dev/null
else
    test "$(docker inspect -f '{{index .Config.Labels "org.wayvia.official-slot"}}' "$name")" = "$slot"
    if [ "$(docker inspect -f '{{.State.Running}}' "$name")" != true ]; then docker start "$name" >/dev/null; fi
fi
docker exec "$name" mkdir -p /var/lock /var/run
netns=$(docker inspect -f '{{.NetworkSettings.SandboxKey}}' "$name")
case "$netns" in /var/run/docker/netns/*|/run/docker/netns/*) ;; *) exit 3 ;; esac
for channel in control data; do
    unit="wayvia-route-slot-$slot-$channel"
    bind="/run/wayvia-route-relays/$slot-$channel.sock"
    dest="$state/control.sock"
    ns=
    if [ "$channel" = data ]; then dest=127.0.0.1:29080; ns="NetworkNamespacePath=$netns"; fi
    if [ "$channel" = data ] && [ -f "/run/systemd/system/$unit.service" ] &&
        ! grep -Fxq "$ns" "/run/systemd/system/$unit.service"; then
        systemctl stop "$unit.socket" "$unit.service"
    fi
    cat > "/run/systemd/system/$unit.socket" <<EOF
[Socket]
ListenStream=$bind
SocketMode=0660
SocketGroup=wayvia-provider
RemoveOnStop=yes
EOF
    cat > "/run/systemd/system/$unit.service" <<EOF
[Service]
ExecStart=/usr/lib/systemd/systemd-socket-proxyd $dest
$ns
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
EOF
done
systemctl daemon-reload
systemctl start "wayvia-route-slot-$slot-data.socket" "wayvia-route-slot-$slot-control.socket"
