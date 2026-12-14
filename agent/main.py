"""Entry point: connect to Telegram, watch the bot and P2 group, run the brain on every task."""
import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import time

import httpx
from openai import OpenAI
from telethon import TelegramClient, events

from . import config as config_mod
from .brain import Brain
from . import ga6 as ga6_mod
from .telegram_io import TelegramIO
from .tools import Guard

GROUP_KEYWORDS = re.compile(
    r"mark|split|answer|agree|agent|game|deadline|guess|vote|choose|decide|task|/", re.I)
ACTIVE_WINDOW = 3 * 3600  # after the bot speaks in the group, watch all teammate messages for 3h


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
    tg = TelegramIO(client, bot, group, me)
    state = load_state(cfg)
    llm = OpenAI(base_url=cfg.llm_base_url, api_key=cfg.llm_api_key)
    owner = me.first_name or "the student"
    brain = Brain(cfg, tg, llm, lambda: Guard(cfg, state, me.phone or ""), owner)
    bot_id = bot.id
    group_id = group.id if group else None

    pending: list[tuple[str, int, str]] = []
    quiet_until = [0.0]
    run_lock = asyncio.Lock()  # one brain run at a time (Telegram and GA6 share it)
    wake = asyncio.Event()

    def relevant_group_msg(ev) -> bool:
        if ev.sender_id == bot_id:
            state["group_bot_active_until"] = time.time() + ACTIVE_WINDOW
            return True
        if ev.mentioned:
            return True
        if time.time() < state.get("group_bot_active_until", 0):
            return True
        return bool(GROUP_KEYWORDS.search(ev.raw_text or ""))

    chats = [bot] + ([group] if group else [])

    @client.on(events.NewMessage(chats=chats))
    async def on_message(ev):
        if ev.out:
            return
        is_bot_chat = ev.chat_id == bot_id or (ev.is_private and ev.sender_id == bot_id)
        chat = "bot" if is_bot_chat else "group"
        if chat == "group" and not relevant_group_msg(ev):
            return
        pending.append((chat, ev.id, (ev.raw_text or "")[:400]))
        wake.set()

    @client.on(events.MessageEdited(chats=[bot]))
    async def on_edit(ev):
        # The bot sometimes edits a message to post a new task or checkpoint.
        if ev.out or time.time() < quiet_until[0]:
            return  # edits caused by our own button clicks
        text = ev.raw_text or ""
        if re.search(r"answer|reply to this message|deadline|checkpoint", text, re.I):
            key = f"edit:{ev.id}:" + hashlib.sha1(text.encode()).hexdigest()[:12]
            if key not in state.setdefault("edits_seen", []):
                state["edits_seen"] = (state["edits_seen"] + [key])[-200:]
                pending.append(("bot", 0, "Edited bot message #%d: %s" % (ev.id, text[:400])))
                wake.set()

    async def run(trigger: str, model: str, **kw):
      async with run_lock:
        log.info("RUN [%s]: %s", model, trigger[:300])
        quiet_until[0] = float("inf")
        try:
            result = await brain.run(trigger, model, **kw)
        except Exception as e:  # noqa: BLE001
            log.exception("run failed")
            if time.time() - state.get("last_error_notice", 0) > 1800:
                state["last_error_notice"] = time.time()
                await tg.notify_owner(f"Run failed: {type(e).__name__}: {e}. I'll retry on the next message or check.")
            save_state(cfg, state)
            quiet_until[0] = time.time() + 60
            return None
        quiet_until[0] = time.time() + 60
        log.info("DONE in %s steps: %s", result["steps"], result["summary"])
        if result["actions"]:
            await tg.notify_owner("\n".join(result["actions"][-10:]) + "\n\n" + result["summary"])
        save_state(cfg, state)
        return result

    def throttled(key: str, seconds: float) -> bool:
        """True if `key` has not fired in the last `seconds` (and marks it fired)."""
        if time.time() - state.get(key, 0) < seconds:
            return False
        state[key] = time.time()
        save_state(cfg, state)
        return True

    async def fetch_games() -> str:
        async with run_lock:
            before = await tg.latest_id("bot")
            sent = await tg.send("bot", "/games")
            return await tg.wait_new("bot", max(before, sent), timeout=30)

    def games_need_action(text: str) -> bool:
        """True if /games shows unfinished games or anything changed since the last check."""
        if not text or text == "(no reply yet)":
            return True  # couldn't tell: let the model look
        norm = re.sub(r"#\d+ \[[^\]]*\]", "", text)                     # message ids/times
        norm = re.sub(r"You have \d+ changes? left today[^.\n]*\.?", "", norm)
        digest = hashlib.sha1(norm.encode()).hexdigest()
        changed = digest != state.get("last_games_digest")
        state["last_games_digest"] = digest
        return "Not attempted" in text or changed

    async def aipipe_remaining() -> float | None:
        """Dollars left in this week's AI Pipe budget, or None if unknown."""
        try:
            async with httpx.AsyncClient(timeout=20) as c:
                r = await c.get(cfg.llm_base_url.split("/openai")[0] + "/usage",
                                headers={"Authorization": f"Bearer {cfg.llm_api_key}"})
            d = r.json()
            return float(d["limit"]) - float(d["cost"])
        except Exception as e:  # noqa: BLE001
            log.warning("Couldn't read AI Pipe usage: %s", e)
            return None

    async def pick_ga6_model() -> str:
        """Strongest model the remaining budget comfortably allows."""
        left = await aipipe_remaining()
        if left is None or left >= 0.75:
            model = cfg.ga6_model
        elif left >= 0.25:
            model = cfg.task_model
        else:
            model = cfg.model
        log.info("GA6 run will use %s (AI Pipe budget left: %s)", model, left)
        return model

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
                        await tg.notify_owner("GA6 watcher is waiting for a login. On your Mac run: "
                                              "cd ~/tds-p2-agent && git pull -q && bash ga6-login.sh")
                    await asyncio.sleep(300)
                    continue
                async with run_lock:
                    status = await gb.poll()
                if not status["logged_in"]:
                    log.warning("GA6: not logged in")
                    if throttled("ga6_logout_notice", 6 * 3600):
                        await tg.notify_owner("GA6 login has expired, so I can't watch the chart question. "
                                              "On your Mac run: cd ~/tds-p2-agent && bash ga6-login.sh")
                    await asyncio.sleep(600)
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
                        model = await pick_ga6_model()
                        await run(trigger, model, extra=extra, include_telegram=False)
                        await asyncio.sleep(30)
                        continue
                elif status["open"]:
                    log.info("GA6 chart open but best score already %s", status.get("best"))
            except Exception:  # noqa: BLE001
                log.exception("GA6 watcher error; restarting browser")
                await gb.stop()
                await asyncio.sleep(60)
            await asyncio.sleep(poll_every)

    async def worker():
        interval = cfg.games_check_hours * 3600
        last_check = state.get("last_games_check", 0)
        if time.time() - last_check > interval:
            await asyncio.sleep(5)
            wake.set()
            pending.append(("check", 0, "startup"))
        while True:
            timeout = max(30, interval - (time.time() - state.get("last_games_check", 0)))
            try:
                await asyncio.wait_for(wake.wait(), timeout=timeout)
                await asyncio.sleep(6)  # let multi-part bot messages arrive
            except asyncio.TimeoutError:
                pending.append(("check", 0, "scheduled"))
            wake.clear()
            batch = [p for p in pending if p[0] == "check" or p[1] == 0 or p[1] > tg.last_seen.get(p[0], 0)]
            pending.clear()
            if not batch:
                continue
            others = [p for p in batch if p[0] != "check"]
            if any(p[0] == "check" for p in batch):
                # Routine check: always send /games ourselves (a model may skip it), and only
                # wake the model if the reply shows something new or unfinished.
                state["last_games_check"] = time.time()
                try:
                    games = await fetch_games()
                except Exception as e:  # noqa: BLE001
                    log.warning("Routine /games failed: %s", e)
                    games = ""
                needs = games_need_action(games)
                save_state(cfg, state)
                if not needs and not others:
                    log.info("Routine check: /games shows nothing new or unfinished")
                    continue
                trigger = ("Routine check found something to handle. I already sent /games; its reply is:\n"
                           f"{games[:3500]}\n\nHandle every game that is 'Not attempted', new, or can "
                           "still be improved and is open. If nothing really needs doing, just finish.")
                if others:
                    trigger += "\nAlso new: " + "; ".join(f"[{c} #{i}] {t}" for c, i, t in others)
            else:
                trigger = "New messages arrived:\n" + "\n".join(f"[{c} #{i}] {t}" for c, i, t in others)
            await run(trigger, cfg.task_model)

    log.info("Online as %s (id %s). Bot=@%s Group=%s Models: tasks=%s ga6=%s fallback=%s",
             owner, me.id, cfg.bot_username, getattr(group, "title", None), cfg.task_model, cfg.ga6_model, cfg.model)
    if not state.get("announced"):
        await tg.notify_owner(
            f"Online. Watching @{cfg.bot_username}" +
            (f" and group '{group.title}'" if group else " (no P2 group set yet)") +
            f". Routine /games check every {cfg.games_check_hours:g}h. I'll log every action here.")
        state["announced"] = True
        save_state(cfg, state)

    asyncio.create_task(worker())
    asyncio.create_task(ga6_loop())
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
