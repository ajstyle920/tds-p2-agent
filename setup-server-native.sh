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
StartLimitIntervalSec=0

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
# Watchdog: every 5 min, restart the agent if it isn't running or its heartbeat is >20 min old.
cat > /usr/local/bin/tds-agent-health <<HEALTH
#!/usr/bin/env bash
HB="$APP/data/heartbeat"
if ! systemctl is-active --quiet tds-agent; then
  echo "tds-agent not active; starting"; systemctl restart tds-agent; exit 0
fi
AGE=\$(( \$(date +%s) - \$(cat "\$HB" 2>/dev/null || echo 0) ))
if [ "\$AGE" -gt 1200 ]; then
  echo "heartbeat is \${AGE}s old; restarting tds-agent"; systemctl restart tds-agent
fi
HEALTH
chmod 755 /usr/local/bin/tds-agent-health
cat > /etc/systemd/system/tds-agent-health.service <<UNIT
[Unit]
Description=Restart tds-agent if it is down or stuck
[Service]
Type=oneshot
ExecStart=/usr/local/bin/tds-agent-health
UNIT
cat > /etc/systemd/system/tds-agent-health.timer <<UNIT
[Unit]
Description=Check tds-agent health every 5 minutes
[Timer]
OnBootSec=3min
OnUnitActiveSec=5min
[Install]
WantedBy=timers.target
UNIT
# Simple control command:  sudo tds-agentctl status|logs|stop|start
cat > /usr/local/bin/tds-agentctl <<CTL
#!/usr/bin/env bash
case "\${1:-status}" in
  status) systemctl is-active tds-agent; echo "heartbeat: \$(( \$(date +%s) - \$(cat $APP/data/heartbeat 2>/dev/null || echo 0) ))s ago";
          systemctl list-timers tds-agent-health.timer --no-pager | sed -n 2p;
          journalctl -u tds-agent --no-pager -o cat -n 400 | grep -E "Question|Out of scope|Flow|RUN|DONE|Routine|quiet|Blocked" | tail -12 ;;
  logs)   journalctl -u tds-agent -f -o cat ;;
  stop)   systemctl stop tds-agent-health.timer tds-agent; echo "stopped (watchdog off too)" ;;
  start)  systemctl start tds-agent tds-agent-health.timer; echo "started" ;;
  *)      echo "usage: tds-agentctl status|logs|stop|start" ;;
esac
CTL
chmod 755 /usr/local/bin/tds-agentctl
systemctl daemon-reload
systemctl enable --now tds-agent tds-agent-health.timer
systemctl restart tds-agent
sleep 12
systemctl --no-pager --lines=12 status tds-agent || true
