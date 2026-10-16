#!/usr/bin/env bash
# Deploy radar-pipeline to a remote host over SSH.
#
#   REMOTE=user@host bash deploy/install.sh
#
# Environment:
#   REMOTE          ssh target (alias or user@host). Required.
#   APP_DIR         install directory on the server   (default /opt/radar-pipeline)
#   VENV_PYTHON     interpreter for the systemd units (default $APP_DIR/backend/.venv/bin/python)
#   RESTART_API=1   also restart radar-api (default: only the frontend restarts)
#
# One-time server setup (venv + `npm ci` + DB + .env + migrations) is NOT done
# here — see the README "部署" section. This script only syncs the source tree,
# installs the systemd units and restarts the front-end.
#
# tar+scp instead of rsync so it works on minimal images without rsync.
set -euo pipefail

REMOTE="${REMOTE:?set REMOTE, e.g. REMOTE=user@host bash deploy/install.sh}"
APP_DIR="${APP_DIR:-/opt/radar-pipeline}"
VENV_PYTHON="${VENV_PYTHON:-$APP_DIR/backend/.venv/bin/python}"
STAGE="/tmp/radar-pipeline-stage.tgz"

cd "$(dirname "$0")/.."

echo "==> Pack source to $STAGE"
tar --exclude='.git' --exclude='data/' --exclude='__pycache__' \
    --exclude='.venv' --exclude='node_modules' --exclude='dist' \
    --exclude='*.db' --exclude='*.log' \
    -czf "$STAGE" ./backend ./frontend ./deploy

echo "==> Copy to ${REMOTE}:$APP_DIR (extract from tarball)"
scp -q "$STAGE" "$REMOTE:$STAGE"
ssh "$REMOTE" "mkdir -p ${APP_DIR} && \
    tar -xzf $STAGE -C ${APP_DIR} && \
    rm -f $STAGE"

rm -f "$STAGE"

echo "==> Install systemd units (APP_DIR=$APP_DIR, VENV_PYTHON=$VENV_PYTHON)"
RENDERED="$(mktemp -d)"
trap 'rm -rf "$RENDERED"' EXIT
for unit in deploy/systemd/*.service deploy/systemd/*.timer; do
    sed -e "s|@APP_DIR@|${APP_DIR}|g" \
        -e "s|@VENV_PYTHON@|${VENV_PYTHON}|g" \
        "$unit" > "$RENDERED/$(basename "$unit")"
done
scp -q "$RENDERED"/* "$REMOTE:/etc/systemd/system/"
ssh "$REMOTE" "systemctl daemon-reload"

echo "==> Restart front-end"
ssh "$REMOTE" "systemctl restart radar-frontend.service"
if [[ "${RESTART_API:-0}" == "1" ]]; then
    echo "==> Restart API (RESTART_API=1)"
    ssh "$REMOTE" "systemctl restart radar-api.service"
fi

echo "==> Done."
ssh "$REMOTE" "systemctl --no-pager is-active radar-api radar-frontend" || true
