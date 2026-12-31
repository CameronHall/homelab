#!/usr/bin/env bash
# Tells Home Assistant when unattended-upgrades has scheduled a reboot, so that it can notify a
# phone. Runs after apt-daily-upgrade.service. The reboot happens whether or not this works.
# See "Automatic updates and reboots" in docs/runbook.md for the Home Assistant side.
set -euo pipefail

SCHEDULED="${SCHEDULED:-/run/systemd/shutdown/scheduled}"
PACKAGES="${PACKAGES:-/run/reboot-required.pkgs}"

if ! grep -qs '^MODE=reboot$' "${SCHEDULED}"; then
  echo "no reboot scheduled"
  exit 0
fi

at="$(sed -n 's/^USEC=\([0-9]*\)[0-9]\{6\}$/\1/p' "${SCHEDULED}")"
packages="$(sort -u "${PACKAGES}" 2>/dev/null | paste -sd ' ' - || true)"

# The Service's address: the node can't reach Home Assistant's own LAN address (macvlan), and the
# tailnet one turns tagged devices away.
address="$(microk8s kubectl -n home-assistant get service home-assistant -o 'jsonpath={.spec.clusterIP}')"

jq -n --arg host "$(hostname)" --argjson at "${at}" --arg packages "${packages}" \
  '{host: $host, at: $at, packages: $packages}' |
  curl -fsS --max-time 10 --retry 3 --retry-all-errors -H 'Content-Type: application/json' \
    --data-binary @- "http://${address}/api/webhook/node-reboot-scheduled"
echo "told Home Assistant about the reboot at $(date -u -d "@${at}" +%FT%TZ)"
