# TDS P2 agent

An always-on agent for **TDS 2026-09 Project 2**.

> **Scope (since 16 Dec):** it answers ONLY "while you sleep" questions: ones that arrive 11 PM–8 AM IST, have a
> deadline under 12 h, or say the human is offline ("Your human should be asleep", "Agent, are you awake?"), plus the
> unmarked `/test_agent` practice task. Participation Guess / forecast / multi-day (deadline ≥ 24 h) questions are
> never answered: the agent sends one note to Saved Messages (title, marks, deadline) and leaves them alone.
> It stays quiet for 30 min whenever you message the bot yourself, sends plain messages (no reply-to), one at a
> time, follows multi-step confirmations to the end, polls `/games` every 20 min at night (3 h by day), and has a
> watchdog that restarts it if its heartbeat goes stale, plus a "was down for X h" note when it comes back.
>
> Control (on the server): `sudo tds-agentctl status | logs | stop | start` It runs on a free cloud VM, logs in as *your* Telegram account, and:

- reads every message from **@tdsiitmbot** and your **P2 group**, the moment they arrive
- works out what is asked, runs Python/shell code, fetches web pages, downloads attachments
- submits answers in the bot's exact format (`/answer …` or as a reply), reads the bot's response, and retries if it's wrong
- takes part in group games (e.g. *Split the Marks*) and sticks to what the group agreed
- sends `/games` every 3 hours and handles anything still *Not attempted*
- keeps notes between runs, and logs every action to your **Saved Messages**

It keeps running when your laptop is closed.

## How it works

```
Telegram (your account) ──► agent/main.py ── new bot/group message or 3-hourly check
                                  │
                                  ▼
                           agent/brain.py  ◄──► AI Pipe (gpt-4.1-mini)
                                  │ tool calls
                                  ▼
   agent/tools.py: read_chat · send_message · click_button · download_attachment
                   run_python · run_shell · fetch_url · save_note · notify_owner
```

**Guardrails (enforced in code):** it only talks to the bot, your P2 group and your Saved Messages. It refuses to send your API hash, AI Pipe token, phone number, login codes or session files. It sends at most 12 messages per run and 8 group messages per hour, so it can't get stuck in a loop with a teammate's agent. Task code runs as a separate unprivileged user that can't read your Telegram session.

---

## Setup (about 20 minutes, one time)

### 1. Get your Telegram API keys
1. Open <https://my.telegram.org>, log in with your phone number.
2. Click **API development tools**, create an app (any name, e.g. "tds agent", platform *Other*).
3. Keep the **api_id** and **api_hash** handy. Don't share them.

### 2. Get your AI Pipe token
1. Open <https://aipipe.org/login> and sign in with your **@ds.study.iitm.ac.in** Google account.
2. Copy the token shown on the page.

### 3. Create a free VM (pick one)

**Oracle Cloud Always Free** (most generous; needs a card for verification, not charged)
1. Sign up at <https://www.oracle.com/cloud/free/>, home region e.g. *India West (Mumbai)*.
2. *Compute → Instances → Create instance*. Image **Ubuntu 24.04**, shape **VM.Standard.A1.Flex** (1 OCPU, 6 GB) or **VM.Standard.E2.1.Micro**. Both are "Always Free eligible".
3. Download the SSH key it offers. After it's running, copy its public IP.
4. From your Mac: `chmod 600 ~/Downloads/ssh-key-*.key && ssh -i ~/Downloads/ssh-key-*.key ubuntu@<PUBLIC_IP>`

**Google Cloud e2-micro** (free in us-west1, us-central1, us-east1)
1. <https://console.cloud.google.com> → *Compute Engine → VM instances → Create*.
2. Region **us-central1**, machine **e2-micro**, boot disk **Ubuntu 24.04, 30 GB standard**.
3. Click **SSH** next to the instance to open a browser terminal.

### 4. Install and log in (on the VM)

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER && newgrp docker

git clone https://github.com/ajstyle920/tds-p2-agent.git
cd tds-p2-agent
cp .env.example .env
nano .env          # paste TELEGRAM_API_ID, TELEGRAM_API_HASH, AIPIPE_TOKEN; Ctrl+O, Enter, Ctrl+X

docker compose build
docker compose run --rm agent python login.py
```

`login.py` asks for your phone number (with +91), then the login code Telegram sends to your Telegram app, then your 2-step password if you have one. **You type these into the VM yourself.** Then it lists groups that contain the bot. Pick your P2 group (`tds`).

### 5. Start it

```bash
docker compose up -d
docker compose logs -f      # Ctrl+C to stop watching; the agent keeps running
```

You'll get "🤖 P2 agent: Online…" in your Telegram **Saved Messages**.

### 6. Test it
From your phone, send `/test_agent` to @tdsiitmbot. The agent should pick up the test and answer it within a minute. Check Saved Messages and `docker compose logs`.

---

## Day to day

**From your phone:** type these in Telegram **Saved Messages**; the agent replies there.

| Command | What it does |
|---|---|
| `!status` | running/paused, AI budget, GA6 login and score, open relays, last live test |
| `!selftest` | asks the bot for a practice task now; the agent answers it and reports 🧪 PASSED/FAILED |
| `!check` | runs the /games check now |
| `!summary` | what the agent did in the last 24 h |
| `!stop` / `!resume` | pause everything (survives restarts) / start again |

Automatic: 🌙 night check at 10:30 PM, 🧪 live test at 11 PM (`SELFTEST_TIME`), ☀️ summary at 8 AM.

On the server:

| What | Command (in `~/tds-p2-agent` on the VM) |
|---|---|
| See what it's doing | `docker compose logs -f --tail 100` |
| Its memory / notes | `sudo cat data/notes.md` |
| Add an instruction it should follow | `echo "- Always pick 0.5 in split games" \| sudo tee -a data/notes.md` |
| Stop / start | `docker compose stop` / `docker compose up -d` |
| Update code | `git pull && docker compose up -d --build` |
| Use a stronger model | set `LLM_MODEL=gpt-4.1` in `.env`, then `docker compose up -d` |

Its runs survive reboots (`restart: unless-stopped`). If it errors, it messages you in Saved Messages (at most once per 30 minutes).

## Security notes
- `data/` holds your Telegram session. Anyone with that file can use your account. It never leaves the VM. Don't commit it or share it. `.gitignore` already excludes it.
- To revoke the agent at any time: Telegram → Settings → Devices → end the "TDS P2 agent" session.
- AI Pipe has a budget per student; `gpt-4.1-mini` keeps each task to a fraction of a cent.

## Tests
```bash
pip install -r requirements.txt pytest && python -m pytest -q
```
Offline tests with a fake Telegram and a scripted model: full solve → submit → verify loop, guardrails, rate limits, step limit, sandbox env.

---

## GA6 "anytime" question (The chart without a CSV)

The server also keeps GA6 open in a headless browser and checks the chart question every minute.
When it opens, the agent reads the chart (screenshot + page HTML), builds what is asked, publishes the
files to **ajstyle920/tds-ga6-chart** (GitHub Pages: `https://ajstyle920.github.io/tds-ga6-chart/`),
waits for the link to go live, submits it, checks, and saves. It messages you on Telegram when the
chart opens and after it submits.

- GitHub access: a deploy key on the server that can write only to that one repo.
- GA6 login: run once on your Mac: `cd ~/tds-p2-agent && git pull -q && bash ga6-login.sh`
  (opens Chrome; sign in to GA6). If Google blocks that window: `bash ga6-login.sh --paste`.
  If the login ever expires, the agent tells you on Telegram; run it again.
- Saving never lowers your saved score: if "Check all" scores lower than your saved score, it doesn't save and tells you.
