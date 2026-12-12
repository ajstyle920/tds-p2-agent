#!/usr/bin/env bash
# One-shot setup on a Mac with Docker Desktop. Run with:
#   bash <(curl -fsSL https://raw.githubusercontent.com/ajstyle920/tds-p2-agent/main/setup-mac.sh)
set -euo pipefail
DIR="$HOME/tds-p2-agent"
say() { printf '\n\033[1;32m== %s\033[0m\n' "$*"; }

say "Checking Docker"
if ! docker info >/dev/null 2>&1; then
  open -a "Docker" 2>/dev/null || open -a "Docker Desktop" 2>/dev/null || true
  for _ in $(seq 60); do docker info >/dev/null 2>&1 && break; sleep 2; done
fi
docker info >/dev/null 2>&1 || { echo "Docker isn't running. Open Docker Desktop, wait for it to start, then run this again."; exit 1; }

say "Getting the code"
if [ -d "$DIR/.git" ]; then git -C "$DIR" pull -q; else git clone -q https://github.com/ajstyle920/tds-p2-agent.git "$DIR"; fi
cd "$DIR"

if [ ! -s .env ] || ! grep -q '^AIPIPE_TOKEN=.\+' .env; then
  say "Your keys (paste each, then press Enter)"
  read -rp  "Telegram api_id (a number): " API_ID </dev/tty
  read -rsp "Telegram api_hash (hidden while you paste): " API_HASH </dev/tty; echo
  read -rsp "AI Pipe token (hidden while you paste): " TOKEN </dev/tty; echo
  {
    printf 'TELEGRAM_API_ID=%s\nTELEGRAM_API_HASH=%s\nAIPIPE_TOKEN=%s\n' "$API_ID" "$API_HASH" "$TOKEN"
    grep -vE '^(TELEGRAM_API_ID|TELEGRAM_API_HASH|AIPIPE_TOKEN)=' .env.example
  } > .env
  chmod 600 .env
  code=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN" \
    -H 'Content-Type: application/json' https://aipipe.org/openai/v1/chat/completions \
    -d '{"model":"gpt-4.1-mini","messages":[{"role":"user","content":"hi"}],"max_tokens":5}' || true)
  if [ "$code" != "200" ]; then
    echo "Warning: AI Pipe test returned HTTP $code. Check the token in $DIR/.env (open -e $DIR/.env)."
  else
    echo "AI Pipe token works."
  fi
fi

say "Building (first time takes a few minutes)"
docker compose build -q

if [ ! -f data/telegram.session ]; then
  say "Telegram login: type your phone (+91...), then the code Telegram sends you"
  docker compose run --rm agent python login.py </dev/tty
fi

say "Starting the agent"
docker compose up -d
pgrep -qf "caffeinate -ims" || (nohup caffeinate -ims >/dev/null 2>&1 &)
sleep 8
docker compose logs --tail 15

say "Done"
echo "The agent is running and restarts by itself. Check Telegram > Saved Messages for 'P2 agent: Online'."
echo "Keep the Mac on power with the lid open overnight (sleep is blocked while it's open)."
echo "Logs:  cd $DIR && docker compose logs -f"
