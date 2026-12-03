#!/usr/bin/env bash
# Run from the app directory on the server by the CI deploy job (and safe to run by hand).
#
# CI deploys with `git reset` + `pip install` + restart; it never re-runs deploy/setup_*.sh. So
# anything that lives outside the repo checkout -- the ffmpeg binary, the systemd unit and its
# drop-ins -- would otherwise never be updated on an existing server. This script brings those
# in line with the repo. Every step fails open: a problem here must not stop a deploy.
#
# Env overrides (for testing): APP_DIR SERVICE_NAME SERVICE_USER SERVICE_HOME UNIT_PATH
set -uo pipefail

APP_DIR="${APP_DIR:-$(pwd)}"
SERVICE_NAME="${SERVICE_NAME:-musicbot}"
SERVICE_USER="${SERVICE_USER:-$(id -un)}"
SERVICE_HOME="${SERVICE_HOME:-$(getent passwd "${SERVICE_USER}" | awk -F: '{print $6}')}"
UNIT_PATH="${UNIT_PATH:-/etc/systemd/system/${SERVICE_NAME}.service}"

sudo=""
if [[ "$(id -u)" -ne 0 ]]; then sudo="sudo"; fi

echo "== ffmpeg"
bash "${APP_DIR}/deploy/install_ffmpeg.sh" || echo "WARNING: could not update ffmpeg; keeping the installed one."

echo "== systemd unit"
rendered="$(mktemp)"
trap 'rm -f "${rendered}"' EXIT
# Same templating as deploy/_common.sh, so a custom APP_DIR / user still works.
sed -e "s#/home/ubuntu/musicbot#${APP_DIR}#g" \
    -e "s#/home/ubuntu/\\.#${SERVICE_HOME:-/home/${SERVICE_USER}}/.#g" \
    -e "s#User=ubuntu#User=${SERVICE_USER}#" \
    "${APP_DIR}/deploy/musicbot.service" > "${rendered}"
if [[ -f "${UNIT_PATH}" ]] && cmp -s "${rendered}" "${UNIT_PATH}"; then
  echo "unit already up to date"
else
  if [[ -f "${UNIT_PATH}" ]]; then
    ${sudo} cp -p "${UNIT_PATH}" "${UNIT_PATH}.bak" && echo "previous unit saved as ${UNIT_PATH}.bak"
  fi
  ${sudo} install -m 0644 "${rendered}" "${UNIT_PATH}" && echo "unit updated" || echo "WARNING: could not update the unit"
fi

echo "== egress filter"
SERVICE_NAME="${SERVICE_NAME}" SERVICE_USER="${SERVICE_USER}" ENV_PATH="${APP_DIR}/.env" \
  bash "${APP_DIR}/deploy/egress_filter.sh" || true

${sudo} systemctl daemon-reload || true
exit 0
