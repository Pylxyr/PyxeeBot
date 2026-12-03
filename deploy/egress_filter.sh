#!/usr/bin/env bash
# Installs a systemd drop-in that stops the bot's process tree (including yt-dlp, ffmpeg and Deno)
# from opening connections to loopback, private, link-local or CGNAT addresses.
#
# Why: the app-level URL check (musicbot/cogs/music/_urlsafety.py) only sees the URL a user
# typed. yt-dlp can hand back a playlist whose segment URLs point anywhere, and ffmpeg fetches
# them (reproduced on ffmpeg 6.1.2 and 8.1.2: an HLS segment URL on a public host made ffmpeg
# request an internal-only HTTP service). The kernel-level filter closes that for every process
# in the unit, including cloud metadata endpoints such as 169.254.169.254.
#
# Safety: DNS resolvers from resolv.conf are allow-listed (the allow list wins over the deny
# list), the result is probed with the same restrictions via systemd-run, and the drop-in is
# removed again if the probe cannot reach the Discord API. This script never fails the install.
#
# Env: SERVICE_NAME (musicbot) SERVICE_USER (current user) ENV_PATH (.env location)
#      RESOLV_CONF (/etc/resolv.conf) DROPIN_DIR   DRY_RUN=1 (print the drop-in, change nothing)
set -uo pipefail

SERVICE_NAME="${SERVICE_NAME:-musicbot}"
SERVICE_USER="${SERVICE_USER:-$(id -un)}"
ENV_PATH="${ENV_PATH:-}"
RESOLV_CONF="${RESOLV_CONF:-/etc/resolv.conf}"
DROPIN_DIR="${DROPIN_DIR:-/etc/systemd/system/${SERVICE_NAME}.service.d}"
DROPIN="${DROPIN_DIR}/10-egress-filter.conf"

DENY="127.0.0.0/8 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 100.64.0.0/10 ::1/128 fc00::/7 fe80::/10"

sudo=""
if [[ "${DRY_RUN:-0}" != "1" && "$(id -u)" -ne 0 ]]; then sudo="sudo"; fi

remove_dropin() {
  ${sudo} rm -f "${DROPIN}"
  ${sudo} rmdir "${DROPIN_DIR}" 2>/dev/null || true
  ${sudo} systemctl daemon-reload 2>/dev/null || true
}

# The LAN-stream opt-in is the opposite of this filter.
if [[ -n "${ENV_PATH}" && -f "${ENV_PATH}" ]]; then
  allow_private="$(awk -F= '$1 == "ALLOW_PRIVATE_URLS" {print tolower($2)}' "${ENV_PATH}" | tail -n 1 | tr -d ' "')"
  if [[ "${allow_private}" == "true" || "${allow_private}" == "1" || "${allow_private}" == "yes" || "${allow_private}" == "on" ]]; then
    echo "egress_filter: ALLOW_PRIVATE_URLS is enabled; not installing the egress filter."
    [[ "${DRY_RUN:-0}" == "1" ]] || remove_dropin
    exit 0
  fi
fi

# Every resolver the host really uses must stay reachable. IPv6 zone ids ("fe80::1%eth0") are
# not valid in IPAddressAllow=.
allow="$(awk '$1 == "nameserver" {sub(/%.*/, "", $2); print $2}' "${RESOLV_CONF}" 2>/dev/null | sort -u | tr '\n' ' ')"
allow="${allow% }"
if [[ -z "${allow}" ]]; then
  echo "egress_filter: no nameserver found in ${RESOLV_CONF}; not installing the egress filter." >&2
  exit 0
fi

content="[Service]
# Installed by deploy/egress_filter.sh. Delete this file to disable the filter.
IPAddressDeny=${DENY}
IPAddressAllow=${allow}
"

if [[ "${DRY_RUN:-0}" == "1" ]]; then
  printf '%s' "${content}"
  exit 0
fi

${sudo} mkdir -p "${DROPIN_DIR}"
printf '%s' "${content}" | ${sudo} tee "${DROPIN}" >/dev/null
${sudo} systemctl daemon-reload

# Probe under exactly these restrictions: resolve + reach a public HTTPS endpoint as the service user.
probe() {
  ${sudo} systemd-run --quiet --wait --collect --pipe \
    -p "User=${SERVICE_USER}" -p "IPAddressDeny=${DENY}" -p "IPAddressAllow=${allow}" \
    "$@" >/dev/null 2>&1
}

if ! command -v systemd-run >/dev/null 2>&1 || ! command -v curl >/dev/null 2>&1; then
  echo "egress_filter: systemd-run or curl missing; cannot verify, removing the filter." >&2
  remove_dropin
  exit 0
fi

if probe curl -fsS -m 20 -o /dev/null https://discord.com/api/v10/gateway; then
  echo "egress_filter: installed (${DROPIN}); public HTTPS and DNS verified under the filter."
  # Best-effort proof the filter actually bites (needs cgroup-v2 + BPF in the kernel).
  if probe curl -sS -m 5 -o /dev/null http://169.254.169.254/; then
    echo "egress_filter: WARNING: link-local address still reachable; the kernel may not enforce IPAddressDeny." >&2
  fi
else
  echo "egress_filter: WARNING: public HTTPS failed under the filter; removing it so the bot keeps working." >&2
  remove_dropin
fi
exit 0
