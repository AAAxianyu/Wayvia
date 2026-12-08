#!/bin/sh
# Runs inside the disposable wayvia-lab-systemd container (network none, private cgroupns).
# Checks the two systemd behaviours wayvia-official-upstream@.service relies on.
set -eu
ip netns add official-probe
cat > /etc/systemd/system/probe-upstream@.service <<'UNIT'
[Unit]
ConditionPathExists=/run/systemd/system/probe-upstream@%i.service.d/netns.conf
[Service]
ExecStart=/bin/sh -c 'readlink /proc/self/ns/net > /run/probe-%i.ns; exec sleep 600'
UNIT
systemctl daemon-reload
host=$(readlink /proc/self/ns/net)
target=$(ip netns exec official-probe readlink /proc/self/ns/net)
systemctl start probe-upstream@a.service
no_dropin_active=$(systemctl is-active probe-upstream@a.service || true)
no_dropin_ran=$(test -e /run/probe-a.ns && echo yes || echo no)
mkdir -p /run/systemd/system/probe-upstream@a.service.d
printf '[Service]\nNetworkNamespacePath=/run/netns/official-probe\n' \
    > /run/systemd/system/probe-upstream@a.service.d/netns.conf
systemctl daemon-reload
systemctl start probe-upstream@a.service
sleep 1
seen=$(cat /run/probe-a.ns)
ip netns delete official-probe
printf '{"host_ns":"%s","target_ns":"%s","without_dropin":{"state":"%s","ran":"%s"},"with_dropin_ns":"%s","in_target":%s,"systemd":"%s"}\n' \
    "$host" "$target" "$no_dropin_active" "$no_dropin_ran" "$seen" \
    "$([ "$seen" = "$target" ] && [ "$seen" != "$host" ] && echo true || echo false)" \
    "$(systemctl --version | head -1)"
