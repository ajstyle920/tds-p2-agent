#!/usr/bin/env bash
# Move the running agent from this Mac to a cloud VM (Ubuntu), keeping the same login.
#   bash ~/tds-p2-agent/move-to-cloud.sh <VM_IP> <path-to-ssh-key.pem> [user]
set -euo pipefail
IP="${1:?Usage: move-to-cloud.sh VM_IP KEY.pem [user]}"
KEY="${2:?Usage: move-to-cloud.sh VM_IP KEY.pem [user]}"
USER_="${3:-azureuser}"
DIR="$HOME/tds-p2-agent"
say() { printf '\n\033[1;32m== %s\033[0m\n' "$*"; }

chmod 600 "$KEY"
SSH=(ssh -i "$KEY" -o StrictHostKeyChecking=accept-new -o ServerAliveInterval=30 "$USER_@$IP")

say "Connecting to $IP"
for _ in $(seq 20); do "${SSH[@]}" true 2>/dev/null && break; sleep 6; done
"${SSH[@]}" true

say "Installing Docker on the server (2-4 minutes)"
"${SSH[@]}" 'bash -s' <<'REMOTE'
set -e
if ! swapon --show | grep -q swapfile; then
  sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap -q /swapfile && sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi
command -v docker >/dev/null || curl -fsSL https://get.docker.com | sudo sh >/dev/null
sudo systemctl enable --now docker >/dev/null
if [ -d ~/tds-p2-agent/.git ]; then git -C ~/tds-p2-agent pull -q; else git clone -q https://github.com/ajstyle920/tds-p2-agent.git ~/tds-p2-agent; fi
echo "server ready"
REMOTE

say "Stopping the agent on this Mac (only one copy may run at a time)"
(cd "$DIR" && docker compose down)
pkill -f "caffeinate -ims" 2>/dev/null || true

say "Copying your settings and Telegram login to the server"
TARCMD=(tar); tar -C "$DIR" -cf /dev/null .env data 2>/dev/null || TARCMD=(sudo tar)
"${TARCMD[@]}" -C "$DIR" -czf - .env data | "${SSH[@]}" 'sudo tar -C ~/tds-p2-agent -xzf - && sudo chmod 600 ~/tds-p2-agent/.env'

say "Building and starting on the server"
"${SSH[@]}" 'set -o pipefail; cd ~/tds-p2-agent && sudo docker compose up -d --build 2>&1 | tail -5' \
  || { echo "Build failed on the server. Restarting the agent on this Mac so nothing is missed."; (cd "$DIR" && docker compose up -d); exit 1; }
sleep 15
"${SSH[@]}" 'cd ~/tds-p2-agent && sudo docker compose logs --tail 10'

say "Done"
echo "The agent now runs 24/7 on $IP, even with your Mac off."
echo "Logs:  ssh -i $KEY $USER_@$IP 'cd tds-p2-agent && sudo docker compose logs -f --tail 50'"
echo "You can undo the sleep tweak on your Mac:  sudo pmset -a disablesleep 0"
