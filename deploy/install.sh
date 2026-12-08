#!/bin/bash
# Installs or updates the veto platform on this server: /opt/veto-platform,
# config /etc/veto-platform.json, data /var/lib/veto-platform, systemd unit
# veto-platform.service (port 2017). Run as root from the repo folder.
set -e
cd "$(dirname "$0")/.."
id veto >/dev/null 2>&1 || useradd --system --home /var/lib/veto-platform --shell /usr/sbin/nologin veto
mkdir -p /opt/veto-platform
rsync -a --delete --exclude .git --exclude .venv --exclude venv --exclude data --exclude __pycache__ --exclude .pytest_cache ./ /opt/veto-platform/
[ -x /opt/veto-platform/venv/bin/python ] || python3 -m venv /opt/veto-platform/venv
/opt/veto-platform/venv/bin/pip install -q -r /opt/veto-platform/requirements.txt
if [ ! -f /etc/veto-platform.json ]; then
  PW=$(python3 -c "import secrets;print(secrets.token_urlsafe(9))")
  printf '{\n  "host": "0.0.0.0",\n  "port": 2017,\n  "data_dir": "/var/lib/veto-platform",\n  "admin_password": "%s",\n  "public_url": ""\n}\n' "$PW" > /etc/veto-platform.json
  chown root:veto /etc/veto-platform.json && chmod 640 /etc/veto-platform.json
  echo "Producer password: $PW (in /etc/veto-platform.json)"
fi
cp deploy/veto-platform.service /etc/systemd/system/veto-platform.service
systemctl daemon-reload
systemctl enable veto-platform >/dev/null
systemctl restart veto-platform
sleep 2
systemctl --no-pager --lines=3 status veto-platform
