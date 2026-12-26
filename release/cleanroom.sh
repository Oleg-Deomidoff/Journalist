#!/bin/bash
# SPDX-License-Identifier: AGPL-3.0-only
# cleanroom.sh <journalist tree> — the README's install on an untouched Fedora 44.
#     WHAT  the tree copied into a fresh systemd container, a plain sudo user runs the sudo line, make install,
#           the first request, make bench, make uninstall; any failure exits non-zero
#     WHY   the release gate: this machine already holds what a stranger's lacks
set -Eeuo pipefail
JOURNALIST=$(realpath "$1")
NAME=journalist-cleanroom-$$
LOG=$(mktemp)
trap 'echo "cleanroom: FAILED, last lines:"; tail -n 40 "$LOG"' ERR

podman build -q -t journalist-cleanroom - >>"$LOG" 2>&1 <<'EOF'
FROM registry.fedoraproject.org/fedora:44
RUN dnf -y -q install systemd sudo git make iproute procps-ng
CMD ["/usr/lib/systemd/systemd"]
EOF

podman run -d --name $NAME --cpus=4 --memory=8g --systemd=always journalist-cleanroom >/dev/null
trap 'podman rm -f $NAME >/dev/null; rm -f "$LOG"' EXIT

# systemctl fails at once until systemd listens
podman exec $NAME timeout 30 bash -c 'until [ -S /run/systemd/private ]; do sleep 0.1; done'
state=$(podman exec $NAME systemctl is-system-running --wait || true)
[[ $state =~ ^(running|degraded)$ ]]
podman exec $NAME bash -c '
    useradd -m -u 1000 -G wheel demo
    echo "demo ALL=(ALL) NOPASSWD: ALL" > /etc/sudoers.d/demo
    loginctl enable-linger demo
    systemctl start user@1000.service'
podman cp "$JOURNALIST" $NAME:/home/demo/Journalist
podman exec $NAME chown -R demo: /home/demo

as_demo() {
    echo "cleanroom: $1"
    podman exec -u demo -w /home/demo/Journalist -e XDG_RUNTIME_DIR=/run/user/1000 \
        -e DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus $NAME \
        bash -o pipefail -c "$2" </dev/null >>"$LOG" 2>&1
}

as_demo "the sudo line make install prints" 'line=$(! make packages | sed -n "s/^    sudo /sudo /p"); test -n "$line"; eval "$line"'
# .env holds the answers the address prompt would take
as_demo "make install" 'printf "JOURNALIST_BIND=127.0.0.1\nJOURNALIST_PORT=7084\n" > .env; make install'
as_demo "make check" 'test -z "$(make check)"'
as_demo "first request" 'curl -fsS -m 20 -o /dev/null http://127.0.0.1:7084/; systemctl --user is-active journalist.service'
as_demo "make bench" 'make bench'
as_demo "make uninstall" 'make uninstall'
echo "cleanroom: pass"
