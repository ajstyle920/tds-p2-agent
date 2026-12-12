#!/usr/bin/env bash
# Run the agent on Ubuntu without Docker, as a systemd service (auto-start, auto-restart).
#   cd ~/tds-p2-agent && sudo bash setup-server-native.sh
set -euo pipefail
APP="$(cd "$(dirname "$0")" && pwd)"
apt-get -qq update >/dev/null
DEBIAN_FRONTEND=noninteractive apt-get -y -qq install python3-venv python3-pip git curl jq build-essential >/dev/null
id runner >/dev/null 2>&1 || useradd --create-home --home-dir /work runner
python3 -m venv /opt/tds-agent/venv
/opt/tds-agent/venv/bin/pip install -q --upgrade pip
/opt/tds-agent/venv/bin/pip install -q --timeout 60 -r "$APP/requirements.txt"
/opt/tds-agent/venv/bin/python -m playwright install --with-deps chromium >/dev/null
mkdir -p "$APP/data" /work && chmod 700 "$APP/data" && chown runner:runner /work
cat > /etc/systemd/system/tds-agent.service <<UNIT
[Unit]
Description=TDS P2 Telegram agent
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$APP
EnvironmentFile=$APP/.env
Environment=DATA_DIR=$APP/data WORK_DIR=/work TZ=Asia/Kolkata PYTHONUNBUFFERED=1
ExecStart=/opt/tds-agent/venv/bin/python -m agent.main
Restart=always
RestartSec=20

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now tds-agent
sleep 12
systemctl --no-pager --lines=12 status tds-agent || true
