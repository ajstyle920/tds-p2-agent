"""Entry point: connect to Telegram, watch the bot and P2 group, run the brain on every task."""
import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import httpx
from openai import OpenAI
from telethon import TelegramClient, events

from . import config as config_mod
from .brain import Brain
from . import ga6 as ga6_mod
from .telegram_io import TelegramIO
from . import scope as scope_mod
from .dispatch import Dispatcher, catch_up
from .budget import Budget
from .handlers import Handlers, journal
from .tools import Guard



def setup_logging(cfg):
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout),
                  logging.FileHandler(cfg.data_dir / "agent.log")],
    )
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def load_state(cfg) -> dict:
    try:
        return json.loads(cfg.state_path.read_text())
    except Exception:  # noqa: BLE001
        return {}


def save_state(cfg, state):
    tmp = cfg.state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(cfg.state_path)


def harden_dirs(cfg):
    """Session + secrets in /data stay root-only; tool code runs as 'runner' in /work."""
    if os.geteuid() != 0:
        return
    os.chmod(cfg.data_dir, 0o700)
    cfg.work_dir.mkdir(parents=True, exist_ok=True)
    try:
        import pwd
        pw = pwd.getpwnam("runner")
        for root, dirs, files in os.walk(cfg.work_dir):
            for p in [root] + [os.path.join(root, n) for n in dirs + files]:
                try:
                    os.chown(p, pw.pw_uid, pw.pw_gid)
                except OSError:
                    pass
    except KeyError:
        pass


async def resolve_group(client, spec: str):
    if not spec:
        return None
    if re.fullmatch(r"-?\d+", spec):
        return await client.get_entity(int(spec))
    async for d in client.iter_dialogs():
        if (d.is_group or d.is_channel) and d.name == spec:
            return d.entity
    raise SystemExit(f"P2 group '{spec}' not found. Run login.py again to pick it.")


async def main():
    cfg = config_mod.load()
    setup_logging(cfg)
    log = logging.getLogger("main")
    harden_dirs(cfg)

    client = TelegramClient(str(cfg.session_path), cfg.api_id, cfg.api_hash,
                            device_model="TDS P2 agent", app_version="1.0")
    await client.connect()
    if not await client.is_user_authorized():
        raise SystemExit("Not logged in. Run: docker compose run --rm agent python login.py")

    me = await client.get_me()
    bot = await client.get_entity(cfg.bot_username)
    group = await resolve_group(client, cfg.group)
    state = load_state(cfg)
    tg = TelegramIO(client, bot, group, me, state)
    llm = OpenAI(base_url=cfg.llm_base_url, api_key=cfg.llm_api_key)
    fallback = (OpenAI(base_url=cfg.fallback_base_url, api_key=cfg.fallback_api_key, max_retries=0, timeout=40)
                if cfg.fallback_api_key else None)
    ga6_fallback = (OpenAI(base_url=cfg.fallback_base_url, api_key=cfg.fallback_api_key, max_retries=0, timeout=150)
                    if cfg.fallback_api_key else None)
    budget = Budget(cfg)
    owner = me.first_name or "the student"
    brain = Brain(cfg, tg, llm, lambda: Guard(cfg, state, me.phone or ""), owner, fallback=fallback, budget=budget)
    handlers = Handlers(state, tg, lambda: save_state(cfg, state), owner)
    bot_id = bot.id

    started = time.time()
    pending: list[tuple[str, int, str, object]] = []   # (chat, msg id, text, date)
    quiet_until = [0.0]
    run_lock = asyncio.Lock()  # one brain run at a time (Telegram and GA6 share it)
    wake = asyncio.Event()
    hb_path = cfg.data_dir / "heartbeat"
    night_poll = float(os.environ.get("NIGHT_POLL_MINUTES", "10")) * 60
    day_poll = cfg.games_check_hours * 3600

    def heartbeat():
        try:
            hb_path.write_text(str(int(time.time())))
        except OSError:
            pass

    def throttled(key: str, seconds: float) -> bool:
        """True if `key` has not fired in the last `seconds` (and marks it fired)."""
        if time.time() - state.get(key, 0) < seconds:
            return False
        state[key] = time.time()
        save_state(cfg, state)
        return True

    for uname in [u.strip().lstrip("@") for u in cfg.relay_dm_from.split(",") if u.strip()]:
        try:
            ent = await client.get_entity(uname)
            tg.dm_entities[uname] = ent
            tg.dm_names[uname] = getattr(ent, "first_name", None) or uname
        except Exception as e:  # noqa: BLE001
            log.warning("Relay DM teammate @%s not found: %s", uname, e)
    if tg.dm_entities:
        log.info("Relay fragments also accepted privately from: %s", ", ".join(tg.dm_entities))

        @client.on(events.NewMessage(chats=list(tg.dm_entities.values()), incoming=True))
        async def on_dm(ev):
            if handlers.relay_active():
                wake.set()   # the next relay tick reads the fragment (that chat is read for nothing else)

    @client.on(events.NewMessage(chats=[bot] + ([group] if group else [])))
    async def on_message(ev):
        if ev.out:
            return
        chat = "bot" if (ev.chat_id == bot_id or (ev.is_private and ev.sender_id == bot_id)) else "group"
        if chat == "group":
            if handlers.relay_active():
                wake.set()   # a teammate may have posted their relay fragment
            flow = state.get("active_flow") or {}
            if not (ev.sender_id == bot_id or (flow.get("allow_group") and time.time() < flow.get("until", 0))):
                return  # teammates chatting: not our business unless an in-scope question needs the group
        pending.append((chat, ev.id, ev.raw_text or "", ev.date))
        wake.set()

    @client.on(events.MessageEdited(chats=[bot]))
    async def on_edit(ev):
        if ev.out or time.time() < quiet_until[0]:
            return  # edits caused by our own button clicks
        text = ev.raw_text or ""
        if scope_mod.is_question(text):
            key = f"edit:{ev.id}:" + hashlib.sha1(text.encode()).hexdigest()[:12]
            if key not in state.setdefault("edits_seen", []):
                state["edits_seen"] = (state["edits_seen"] + [key])[-200:]
                pending.append(("bot", ev.id, text, ev.edit_date or ev.date))
                wake.set()

    async def run(trigger: str, model: str, **kw):
      sc = kw.get("scope")
      kind = "ga6" if (sc is not None and getattr(sc, "kind", "") == "ga6") else "p2"
      choice = await budget.pick(kind)
      if choice is None:
          log.warning("No LLM budget for a %s run; skipped", kind)
          if throttled(f"nobudget_notice:{kind}", 6 * 3600):
              await tg.notify_owner(f"⚠️ Skipped a {kind.upper()} run: {await budget.status_line()}.")
          return None
      provider, model = choice
      if kind == "ga6" and ga6_fallback is not None:
          kw["fallback_models"] = [m.strip() for m in cfg.ga6_fallback_model.split(",") if m.strip()]
          kw["fallback_client"] = ga6_fallback
      async with run_lock:
        log.info("RUN [%s/%s]: %s", provider, model, trigger[:300])
        quiet_until[0] = float("inf")
        try:
            result = await brain.run(trigger, model, provider=provider, **kw)
        except Exception as e:  # noqa: BLE001
            log.exception("run failed")
            if throttled("last_error_notice", 1800):
                await tg.notify_owner(f"Run failed: {type(e).__name__}: {e}. {await budget.status_line()}. "
                                      "I'll retry on the next message or check.")
            save_state(cfg, state)
            quiet_until[0] = time.time() + 60
            return None
        quiet_until[0] = time.time() + 60
        log.info("DONE in %s steps: %s", result["steps"], result["summary"])
        if result["actions"]:
            await tg.notify_owner("\n".join(result["actions"][-10:]) + "\n\n" + result["summary"])
        save_state(cfg, state)
        return result

    async def fetch_games() -> tuple[int, str]:
        async with run_lock:
            before = await tg.latest_id("bot")
            sent = await tg.send("bot", "/games")
            text = await tg.wait_new("bot", max(before, sent), timeout=30)
            mid = await tg.latest_id("bot")
            return mid, text

    dispatcher = Dispatcher(state, tg, run, lambda: save_state(cfg, state), fetch_games, cfg.task_model,
                            handlers=handlers, owner=owner)

    async def ga6_loop():
        """Watch GA6's anytime question; when it opens, run the brain with GA6 tools."""
        if os.environ.get("GA6_ENABLED", "1") != "1":
            return
        gb = ga6_mod.GA6Browser(cfg)
        pub = ga6_mod.Publisher(cfg)
        poll_every = int(os.environ.get("GA6_POLL_SECONDS", "60"))
        attempts: dict[str, int] = {}
        await asyncio.sleep(20)
        while True:
            try:
                if not gb.has_login:
                    if throttled("ga6_nologin_notice", 24 * 3600):
                        await tg.notify_owner("GA6 watcher has no login saved yet. On your Mac run: "
                                              "cd ~/tds-p2-agent && git pull -q && bash ga6-login.sh")
                    await asyncio.sleep(300)
                    continue
                async with run_lock:
                    status = await gb.poll()
                if not status["logged_in"]:
                    state["ga6_status"] = {"t": time.time(), "logged_in": False}
                    # A slow first page load (e.g. right after a restart) looks like "logged out". The saved
                    # login lasts weeks, so only warn after 30+ minutes of failures with fresh browsers.
                    state.setdefault("ga6_fail_since", time.time())
                    state["ga6_fail_count"] = state.get("ga6_fail_count", 0) + 1
                    save_state(cfg, state)
                    log.warning("GA6: not logged in (check %d, failing for %.0f min)", state["ga6_fail_count"],
                                (time.time() - state["ga6_fail_since"]) / 60)
                    if (state["ga6_fail_count"] >= 4 and time.time() - state["ga6_fail_since"] >= 1800
                            and throttled("ga6_logout_notice", 6 * 3600)):
                        state["ga6_logout_notified"] = True
                        save_state(cfg, state)
                        await tg.notify_owner(
                            "⚠️ GA6 has looked logged out for 30+ minutes (4 checks, fresh browser each time), so "
                            "I can't watch the chart question. On your Mac run: "
                            "cd ~/tds-p2-agent && git pull -q && bash ga6-login.sh")
                    async with run_lock:
                        try:
                            await gb.start()     # fresh browser for the next check
                        except Exception as e:  # noqa: BLE001
                            log.warning("GA6 browser restart failed: %s", e)
                    await asyncio.sleep(300)
                    continue
                if state.pop("ga6_fail_since", None) is not None:
                    state.pop("ga6_fail_count", None)
                    if state.pop("ga6_logout_notified", None):
                        await tg.notify_owner("✅ GA6 login works again; ignore my earlier GA6 login warning.")
                    save_state(cfg, state)
                state["ga6_status"] = {"t": time.time(), "open": bool(status["open"]), "best": status.get("best")}
                if status.get("best") is not None and status.get("best") != state.get("ga6_best_logged"):
                    if state.get("ga6_best_logged") is not None:
                        journal(state, f"📈 GA6 chart best score is now {status['best']}")
                    state["ga6_best_logged"] = status.get("best")
                if state.get("paused"):
                    await asyncio.sleep(poll_every)
                    continue
                if time.time() - state.get("ga6_last_ok", 0) > 3600:
                    log.info("GA6 watcher OK: logged in, chart %s, best score %s",
                             "OPEN" if status["open"] else "closed", status.get("best"))
                    state["ga6_last_ok"] = time.time()
                    save_state(cfg, state)
                if status["open"] and (status.get("best") or 0) < 1:
                    key = hashlib.sha1(status["text"][:400].encode()).hexdigest()[:10]
                    attempts[key] = attempts.get(key, 0) + 1
                    if attempts[key] <= 4:
                        if attempts[key] == 1:
                            await tg.notify_owner("GA6 chart question is OPEN. Working on it now.")
                        trigger = (f"GA6 question '{ga6_mod.QUESTION_TITLE}' is OPEN now (attempt {attempts[key]}). "
                                   f"It closes soon, so work fast. Current card text:\n{status['text'][:3000]}")
                        extra = ga6_mod.GA6Tools(gb, pub, owner)
                        await run(trigger, cfg.task_model, extra=extra, include_telegram=False, max_steps=60,
                                  scope=scope_mod.Scope(kind="ga6", key="ga6", title=ga6_mod.QUESTION_TITLE))
                        await asyncio.sleep(30)
                        continue
                elif status["open"]:
                    log.info("GA6 chart open but best score already %s", status.get("best"))
            except Exception:  # noqa: BLE001
                log.exception("GA6 watcher error; restarting browser")
                await gb.stop()
                await asyncio.sleep(60)
            await asyncio.sleep(poll_every)

    def poll_interval() -> float:
        return night_poll if scope_mod.is_night(datetime.now(timezone.utc)) else day_poll

    async def night_report():
        """Every evening ~10:30 PM IST: prove the night watch works (LLMs reachable, GA6 login) before sleep."""
        now = datetime.now(scope_mod.IST)
        if now.hour != 22 or now.minute < 30 or state.get("night_report") == now.strftime("%Y-%m-%d"):
            return
        state["night_report"] = now.strftime("%Y-%m-%d")
        save_state(cfg, state)
        fb = "no backup key"
        if fallback is not None:
            fb = "backup LLM FAILED"
            for m in [x.strip() for x in cfg.fallback_model.split(",") if x.strip()]:
                try:
                    await asyncio.to_thread(fallback.chat.completions.create, model=m,
                                            messages=[{"role": "user", "content": "Reply with OK"}], max_tokens=200)
                    fb = f"backup LLM {m} answered"
                    break
                except Exception as e:  # noqa: BLE001
                    fb = f"backup LLM FAILED ({m}: {type(e).__name__})"
        st_at = os.environ.get("SELFTEST_TIME", "23:00").strip()
        paused = " ⏸ I'm PAUSED (send !resume)." if state.get("paused") else ""
        await tg.notify_owner(f"🌙 Night watch on.{paused} {await budget.status_line()}; {fb}. Code handlers ready: "
                              "awake, test_agent, Agent Relay. /games every "
                              f"{night_poll / 60:.0f} min until 8 AM."
                              + (f" Live test (/test_agent) at {st_at}." if st_at else ""))

    def ist_now():
        return datetime.now(scope_mod.IST)

    async def selftest_daily():
        """Once a night (SELFTEST_TIME, default 23:00 IST) prove the whole path works: ask the bot for a
        practice task; the normal pipeline answers it in code and reports 🧪 PASS/FAIL in Saved Messages."""
        at = os.environ.get("SELFTEST_TIME", "23:00").strip()
        if not at:
            return
        now = ist_now()
        hh, mm = (int(x) for x in at.split(":"))
        today = now.strftime("%Y-%m-%d")
        if state.get("selftest_day") == today or (now.hour, now.minute) < (hh, mm):
            return
        if state.get("paused"):
            state["selftest_day"] = today
            save_state(cfg, state)
            return
        if await tg.owner_active():
            if now.hour == 23 and now.minute >= 50:
                state["selftest_day"] = today
                save_state(cfg, state)
                await tg.notify_owner("🧪 Skipped tonight's live test: you were active in the bot chat. "
                                      "Send !selftest here if you want it.")
            return   # try again on the next loop
        state["selftest_day"] = today
        await handlers.start_selftest("nightly")

    def journal_since(ts: float) -> list[str]:
        return [line for t, line in state.get("journal", []) if t >= ts]

    async def summary(since: float, title: str):
        lines = journal_since(since)
        st = state.get("selftest") or {}
        test = ""
        if st.get("start", 0) >= since:
            test = {"pass": "🧪 Live test: PASSED", "fail": "🧪 Live test: FAILED",
                    "waiting": "🧪 Live test: still waiting"}.get(st.get("status"), "")
        body = "\n".join("• " + l for l in lines[-25:]) if lines else "• Quiet: nothing needed me."
        await tg.notify_owner(f"{title}\n{body}" + (f"\n{test}" if test else "") + f"\n{await budget.status_line()}")

    async def morning_summary():
        now = ist_now()
        today = now.strftime("%Y-%m-%d")
        if now.hour < 8 or now.hour >= 12 or state.get("morning_day") == today:
            return
        state["morning_day"] = today
        save_state(cfg, state)
        since = (now.replace(hour=20, minute=0, second=0, microsecond=0)
                 - timedelta(days=1)).timestamp()
        await summary(since, "☀️ Good morning. What I did since 8 PM:")

    async def status_text() -> str:
        now = time.time()
        g = state.get("ga6_status") or {}
        if not g:
            ga6 = "GA6: not checked yet"
        elif g.get("logged_in") is False:
            ga6 = "GA6: ⚠️ looks logged out"
        else:
            ga6 = (f"GA6: logged in, chart {'OPEN' if g.get('open') else 'closed'}, best {g.get('best')}"
                   f" (checked {(now - g['t']) / 60:.0f} min ago)")
        relays = []
        for rid, c in state.get("relays", {}).items():
            if not c.get("submitted") and now <= c["deadline"] + 60:
                miss = [i for i in range(1, c["n"] + 1) if str(i) not in c["frags"]]
                relays.append(f"{rid}: have {len(c['frags'])}/{c['n']}" + (f", missing {miss}" if miss else ""))
        st = state.get("selftest") or {}
        test = (f"{st.get('status', '?').upper()} at "
                f"{datetime.fromtimestamp(st['start'], scope_mod.IST):%d %b %I:%M %p}") if st.get("start") else "never"
        last = state.get("last_games_check", 0)
        return "\n".join([
            "📊 Status: " + ("⏸ PAUSED (send !resume)" if state.get("paused") else "▶️ running"),
            f"Up for {(now - started) / 3600:.1f} h · last /games check {(now - last) / 60:.0f} min ago"
            if last else f"Up for {(now - started) / 3600:.1f} h",
            await budget.status_line(),
            ga6,
            "Relay: " + ("; ".join(relays) if relays else "none open"),
            f"Last live test: {test}",
            f"Logged today: {len(journal_since(ist_now().replace(hour=0, minute=0, second=0).timestamp()))} item(s)",
        ])

    HELP = ("Commands (type here in Saved Messages):\n"
            "!status  what I'm doing, budget, GA6, relays, last live test\n"
            "!selftest  ask the bot for a practice task now and report PASS/FAIL\n"
            "!check  run the /games check now\n"
            "!summary  what I did in the last 24 h\n"
            "!stop  pause everything (survives restarts)  ·  !resume  start again\n"
            "!help  this list")

    commands: list[str] = []

    @client.on(events.NewMessage(chats=[me.id], pattern=r"^\s*!\w+"))
    async def on_command(ev):
        cmd = (ev.raw_text or "").strip().split()[0].lower()
        log.info("Owner command: %s", cmd)
        try:
            if cmd in ("!status", "!s"):
                await tg.notify_owner(await status_text())
            elif cmd in ("!stop", "!pause"):
                state["paused"] = True
                save_state(cfg, state)
                journal(state, "⏸ Paused by you")
                await tg.notify_owner("⏸ Paused. I won't answer, open, post or submit anything until you send "
                                      "!resume (this survives restarts).")
            elif cmd in ("!resume", "!start"):
                state.pop("paused", None)
                state["last_games_check"] = 0   # look at /games right away
                save_state(cfg, state)
                journal(state, "▶️ Resumed by you")
                await tg.notify_owner("▶️ Resumed. Checking /games now.")
                wake.set()
            elif cmd in ("!selftest", "!test", "!check") and state.get("paused"):
                await tg.notify_owner("I'm paused; send !resume first.")
            elif cmd in ("!selftest", "!test", "!check", "!summary"):
                commands.append(cmd)
                await tg.notify_owner({"!check": "🔎 Checking /games now…",
                                       "!summary": "📝 Preparing the summary…"}.get(cmd, "🧪 Starting the live test…"))
                wake.set()
            else:
                await tg.notify_owner(HELP)
        except Exception as e:  # noqa: BLE001
            log.warning("command %s failed: %s", cmd, e)

    async def run_commands():
        while commands:
            cmd = commands.pop(0)
            if cmd in ("!selftest", "!test"):
                if state.get("paused"):
                    await tg.notify_owner("I'm paused; send !resume first.")
                else:
                    await handlers.start_selftest("on request")
            elif cmd == "!check":
                if state.get("paused"):
                    await tg.notify_owner("I'm paused; send !resume first.")
                else:
                    await dispatcher.routine_check()
                    await tg.notify_owner("🔎 /games checked. Send !status or !summary for details.")
            elif cmd == "!summary":
                await summary(time.time() - 86400, "📝 What I did in the last 24 h:")

    async def guarded(name, coro):
        try:
            await coro
        except Exception as e:  # noqa: BLE001
            log.warning("%s failed: %s", name, e)

    last_sweep = [time.time()]
    sweep_every = float(os.environ.get("SWEEP_SECONDS", "120"))

    async def worker():
        while True:
            heartbeat()
            due = state.get("last_games_check", 0) + poll_interval() - time.time()
            cap = 45 if handlers.relay_active() else 120
            if (state.get("selftest") or {}).get("status") == "waiting":
                cap = 30
            try:
                await asyncio.wait_for(wake.wait(), timeout=max(5, min(due, cap)))
                await asyncio.sleep(3)  # let multi-part bot messages arrive
            except asyncio.TimeoutError:
                pass
            wake.clear()
            paused = bool(state.get("paused"))
            batch = list(pending)
            pending.clear()
            if time.time() - last_sweep[0] >= sweep_every:
                # Telegram can drop live updates (reconnects, flood waits): re-read the bot chat every 2 min.
                last_sweep[0] = time.time()
                try:
                    missed = await catch_up(tg, state)
                    if missed:
                        log.info("Sweep: %d bot message(s) found that no live event delivered", len(missed))
                        batch.extend(missed)
                except Exception as e:  # noqa: BLE001
                    log.warning("Sweep failed: %s", e)
            if batch and not paused:
                await dispatcher.handle_incoming(batch)
            elif batch:
                for chat, mid, _t, _d in batch:
                    if chat == "bot" and mid:
                        state["last_bot_id"] = max(state.get("last_bot_id", 0), mid)
                save_state(cfg, state)
            await guarded("Commands", run_commands())
            if not paused:
                await guarded("Relay tick", handlers.tick_all())
                await guarded("Self-test", selftest_daily())
            await guarded("Self-test check", handlers.check_selftest())
            await guarded("Night report", night_report())
            await guarded("Morning summary", morning_summary())
            if not paused and time.time() - state.get("last_games_check", 0) >= poll_interval():
                try:
                    await dispatcher.routine_check()
                except Exception as e:  # noqa: BLE001
                    log.warning("Routine check failed: %s", e)

    async def supervise(name, fn):
        """Keep a loop alive: if it crashes, log, tell the owner (throttled) and restart it."""
        while True:
            try:
                await fn()
                return          # the loop chose to stop (e.g. GA6_ENABLED=0): don't spin
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.exception("%s crashed; restarting in 30s", name)
                if throttled(f"crash_notice:{name}", 3600):
                    await tg.notify_owner(f"My {name} loop crashed ({type(e).__name__}: {e}); restarted it.")
                await asyncio.sleep(30)

    # Downtime report: the heartbeat file says when we were last alive.
    try:
        last_alive = int(hb_path.read_text().strip())
    except (OSError, ValueError):
        last_alive = 0
    down_for = time.time() - last_alive if last_alive else 0
    heartbeat()

    log.info("Online as %s (id %s). Bot=@%s Group=%s Models: tasks=%s backup=%s (%s). Scope: odd-hour/short-deadline only",
             owner, me.id, cfg.bot_username, getattr(group, "title", None), cfg.task_model, cfg.fallback_model,
             "key set" if fallback else "NO KEY")
    if down_for > 3600:
        since = datetime.fromtimestamp(last_alive, timezone.utc).astimezone(scope_mod.IST)
        await tg.notify_owner(f"⚠️ I was down for {down_for / 3600:.1f} h (since {since:%a %d %b %I:%M %p IST}). "
                              "Back online now and watching.")
    if not state.get("announced_v4"):
        await tg.notify_owner(
            "Upgraded (v4):\n"
            "• Agent Relay: if a teammate corrects a typo in their fragment, the latest post counts; wrong-length "
            "fragments and old relays are ignored; if the bot rejects the trio I resubmit only a corrected one.\n"
            f"• Live test every night at {os.environ.get('SELFTEST_TIME', '23:00') or 'off'}: I ask the bot for a "
            "practice task and report 🧪 PASSED/FAILED here.\n"
            "• If the bot says an answer is wrong, I re-solve once with its feedback and never resend the same "
            "answer; I never retry when it says submissions are closed.\n"
            "• ☀️ Morning summary at 8 AM of what I did overnight.\n"
            "• Bot chat re-checked every 2 min, so no task is missed if Telegram drops a live update.\n\n"
            + HELP)
        state["announced_v4"] = True
        state["announced_v3"] = True
        state["announced_v2"] = True
        save_state(cfg, state)
    if not state.get("announced_v3"):
        await tg.notify_owner(
            "Upgraded (v3): awake / test_agent / Agent Relay are now solved in plain code (no LLM needed). Relay: I "
            "post my fragment in the group right away, collect the others, remind the group, and submit. AI Pipe "
            "is kept for P2 (GA6 uses the free backup LLM). Failures on marked questions are also posted in the "
            f"group. Every night at 10:30 PM I'll confirm the night watch works. {await budget.status_line()}.")
        state["announced_v3"] = True
        state["announced_v2"] = True
        save_state(cfg, state)
    if not state.get("announced_v2"):
        await tg.notify_owner(
            "Updated rules: I now ONLY answer odd-hour / short-deadline questions (11 PM–8 AM IST, deadline under "
            "12 h, or 'your human should be asleep'). Everything else I just flag here for you. I stay quiet "
            "for 30 min whenever you message the bot yourself, and I never touch Participation Guess.")
        state["announced_v2"] = True
        save_state(cfg, state)

    try:
        missed = await catch_up(tg, state)
        save_state(cfg, state)
        if missed:
            log.info("Catch-up: %d bot message(s) arrived while I was down", len(missed))
            pending.extend(missed)
            wake.set()
    except Exception as e:  # noqa: BLE001
        log.warning("Catch-up failed: %s", e)

    asyncio.create_task(supervise("Telegram", worker))
    asyncio.create_task(supervise("GA6", ga6_loop))
    await client.run_until_disconnected()


def entry():
    while True:
        try:
            asyncio.run(main())
            logging.getLogger("main").warning("Disconnected; reconnecting in 15s")
            time.sleep(15)
        except SystemExit:
            raise
        except Exception:  # noqa: BLE001
            logging.getLogger("main").exception("Crashed; restarting in 30s")
            time.sleep(30)


if __name__ == "__main__":
    entry()
