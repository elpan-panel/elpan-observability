#!/bin/bash

# This file is part of Elpan software.
#
# (c) PT Elpan Solusi Digital <https://elpan.io>
#
# For the full copyright and license information, please view the LICENSE file
# that was distributed with this source code.

#
# podman-health.sh [user...]: the containers' health for node_exporter's
# textfile collector, in the families an Elpan server sends, so the central
# server's rules apply (vmalert/rules/host.yaml):
#
#   elpan_podman_container_healthy{container,owner}   ContainerUnhealthy
#       a running container with a health check: 1 healthy, 0 unhealthy or
#       still starting (the rule waits 8 minutes, which a start does not)
#   elpan_podman_container_running{container,owner}   ContainerNotRunning
#       a container whose restart policy says it should always run
#       (always, unless-stopped: what compose's restart: always gives):
#       1 running, 0 not. Containers without one (a one-off run, a quadlet,
#       whose systemd unit is watched instead) are left out.
#
# owner is the user whose podman runs it: root's containers, then each
# user's given (rootless podman; the user needs lingering, loginctl
# enable-linger). Run as root, every minute (podman-health.timer). Writes
# $TEXTFILE_DIR/podman.prom (default /var/lib/node_exporter/textfile_collector)
# whole or not at all, so a failing run leaves the file to age, which the
# textfile freshness rule catches (local-vmalert/freshness.yaml).

set -euo pipefail

dir=${TEXTFILE_DIR:-/var/lib/node_exporter/textfile_collector}
out=$dir/podman.prom
tmp=$(mktemp "$dir/.podman.prom.XXXXXX")
trap 'rm -f "$tmp"' EXIT

as() {
    local user=$1
    shift
    if [[ $user == root ]]; then
        podman "$@"
    else
        local uid
        uid=$(id -u "$user")
        runuser -u "$user" -- env XDG_RUNTIME_DIR="/run/user/$uid" podman "$@"
    fi
}

healthy=()
running=()
for user in root "$@"; do
    ids=$(as "$user" ps -aq) || { echo "podman-health: podman ps as $user failed" >&2; exit 1; }
    [[ -n $ids ]] || continue
    # A container removed since ps makes inspect fail for it alone; the
    # others still print
    # shellcheck disable=SC2086
    while read -r name status policy health; do
        name=${name#/}
        [[ $name =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || continue
        labels="container=\"$name\",owner=\"$user\""
        if [[ $policy == always || $policy == unless-stopped ]]; then
            running+=("elpan_podman_container_running{$labels} $([[ $status == running ]] && echo 1 || echo 0)")
        fi
        if [[ $status == running && -n $health ]]; then
            healthy+=("elpan_podman_container_healthy{$labels} $([[ $health == healthy ]] && echo 1 || echo 0)")
        fi
    done < <(as "$user" inspect --type container \
        --format '{{.Name}} {{.State.Status}} {{.HostConfig.RestartPolicy.Name}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' \
        $ids 2>/dev/null || :)
done

{
    echo '# HELP elpan_podman_container_healthy Whether a running container with a health check is healthy (1) or not (0: unhealthy or starting).'
    echo '# TYPE elpan_podman_container_healthy gauge'
    for l in ${healthy[@]+"${healthy[@]}"}; do echo "$l"; done
    echo '# HELP elpan_podman_container_running Whether a container whose restart policy says it should always run is running (1) or not (0).'
    echo '# TYPE elpan_podman_container_running gauge'
    for l in ${running[@]+"${running[@]}"}; do echo "$l"; done
} > "$tmp"
chmod 0644 "$tmp"
mv "$tmp" "$out"
trap - EXIT
