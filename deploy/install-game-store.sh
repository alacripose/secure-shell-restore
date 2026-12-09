#!/usr/bin/env bash
# Install the permanent game-learning store worker on the Debian host.
#
# Usage: sudo deploy/install-game-store.sh [SOURCE] [STATUS_EXPORT]
#
# SOURCE defaults to this checkout. STATUS_EXPORT is optional: when supplied, the same status file
# the worker writes under /var/lib/secure-shell is also written there for another project to read.
# The export path is local configuration and never appears in the tracked unit.
set -euo pipefail

SOURCE=${1:-"$(cd "$(dirname "$0")/.." && pwd)"}
STATUS_EXPORT=${2:-}
TARGET=/opt/secure-shell-game

if [ "$(id -u)" -ne 0 ]; then
  echo "refused: install-root-required: run this on the Debian host as root" >&2
  exit 1
fi
if [ ! -f /etc/secure-shell/mongo-uri.cred ]; then
  echo "refused: game-credential-absent: /etc/secure-shell/mongo-uri.cred" >&2
  exit 1
fi
if ! systemctl is-active --quiet mongod; then
  echo "refused: mongo-absent: mongod is not active" >&2
  exit 1
fi
if ! systemctl is-active --quiet secure-shell-axis; then
  echo "refused: axis-absent: secure-shell-axis is not active" >&2
  exit 1
fi

install -d "$TARGET/impl/packages" "$TARGET/impl/game"
install -m 0644 "$SOURCE/impl/__init__.py" "$TARGET/impl/__init__.py"
install -m 0644 "$SOURCE/impl/packages/__init__.py" "$TARGET/impl/packages/__init__.py"
install -m 0644 "$SOURCE/impl/packages/identity.py" "$TARGET/impl/packages/identity.py"
install -m 0644 "$SOURCE/impl/packages/mongo_store.py" "$TARGET/impl/packages/mongo_store.py"
install -m 0644 "$SOURCE/impl/game/__init__.py" "$TARGET/impl/game/__init__.py"
install -m 0644 "$SOURCE/impl/game/admission.py" "$TARGET/impl/game/admission.py"
install -m 0644 "$SOURCE/impl/game/worker.py" "$TARGET/impl/game/worker.py"

install -d -o secure-shell -g secure-shell /var/lib/secure-shell/game-inbox
install -d -o secure-shell -g secure-shell /var/lib/secure-shell/game-archive
install -m 0644 "$SOURCE/deploy/secure-shell-game-store.service" \
  /etc/systemd/system/secure-shell-game-store.service

if [ -n "$STATUS_EXPORT" ]; then
  install -d "$(dirname "$STATUS_EXPORT")"
  install -d /etc/systemd/system/secure-shell-game-store.service.d
  printf '%s\n' '[Service]' \
    "Environment=GAME_STORE_STATUS_EXPORT=$STATUS_EXPORT" \
    "ReadWritePaths=$(dirname "$STATUS_EXPORT")" \
    > /etc/systemd/system/secure-shell-game-store.service.d/export.conf
else
  rm -f /etc/systemd/system/secure-shell-game-store.service.d/export.conf
fi

systemctl daemon-reload
systemctl enable secure-shell-game-store.service
systemctl restart secure-shell-game-store.service
sleep 3
systemctl is-active secure-shell-game-store.service
