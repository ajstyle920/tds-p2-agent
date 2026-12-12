#!/usr/bin/env bash
# Log the server's GA6 watcher in, using your own browser login. Run on your Mac:
#   cd ~/tds-p2-agent && git pull -q && bash ga6-login.sh          (opens a Chrome window to sign in)
#   cd ~/tds-p2-agent && bash ga6-login.sh --paste                  (if Google blocks that window)
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
IP="${TDS_SERVER:-40.80.83.188}"
KEY="${TDS_KEY:-$HOME/Downloads/tds-agent-key.pem}"
[ -f "$KEY" ] || KEY="$(ls "$HOME"/Documents/tds-agent-key.pem "$HOME"/tds-agent-key.pem 2>/dev/null | head -1)"
[ -f "$KEY" ] || { echo "Can't find tds-agent-key.pem. Run again with TDS_KEY=/path/to/tds-agent-key.pem"; exit 1; }
chmod 600 "$KEY"
cd "$DIR"

if [ ! -x .ga6venv/bin/python ]; then
  echo "== One-time setup (about a minute)"
  python3 -m venv .ga6venv
fi
.ga6venv/bin/pip install -q --upgrade pip playwright

OUT="$(mktemp)"; chmod 600 "$OUT"; trap 'rm -f "$OUT"' EXIT
.ga6venv/bin/python ga6_login.py "$OUT" "$@"

echo "== Sending the login to your server"
ssh -i "$KEY" -o StrictHostKeyChecking=accept-new "azureuser@$IP" \
  'sudo tee tds-p2-agent/data/ga6_state.json >/dev/null && sudo chmod 600 tds-p2-agent/data/ga6_state.json' < "$OUT"
echo "Done. The server starts watching GA6 within 5 minutes."
echo "If the login ever expires, it messages you on Telegram; just run this again."
