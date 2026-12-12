"""Entry point: connect to Telegram, watch the bot and P2 group, run the brain on every task."""
import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import time

from openai import OpenAI
from telethon import TelegramClient, events

from . import config as config_mod
from .brain import Brain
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

    async def run(trigger: str, model: str):
        log.info("RUN [%s]: %s", model, trigger[:300])
        quiet_until[0] = float("inf")
        try:
            result = await brain.run(trigger, model)
        except Exception as e:  # noqa: BLE001
            log.exception("run failed")
            if time.time() - state.get("last_error_notice", 0) > 1800:
                state["last_error_notice"] = time.time()
                await tg.notify_owner(f"Run failed: {type(e).__name__}: {e}. I'll retry on the next message or check.")
            save_state(cfg, state)
            quiet_until[0] = time.time() + 60
            return
        quiet_until[0] = time.time() + 60
        log.info("DONE in %s steps: %s", result["steps"], result["summary"])
        if result["actions"]:
            await tg.notify_owner("\n".join(result["actions"][-10:]) + "\n\n" + result["summary"])
        save_state(cfg, state)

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
            if any(p[0] == "check" for p in batch):
                state["last_games_check"] = time.time()
                trigger = ("Routine check. Send /games to the bot, then handle every game that is "
                           "'Not attempted' or needs an update and is still open. Also act on anything "
                           "new in the group. If nothing needs doing, just finish.")
                others = [p for p in batch if p[0] != "check"]
                if others:
                    trigger += "\nAlso new: " + "; ".join(f"[{c} #{i}] {t}" for c, i, t in others)
            else:
                trigger = "New messages arrived:\n" + "\n".join(f"[{c} #{i}] {t}" for c, i, t in batch)
            # Real tasks get the stronger model; quiet routine checks use the cheap one.
            routine_only = all(p[0] == "check" for p in batch)
            await run(trigger, cfg.model if routine_only else cfg.task_model)

    log.info("Online as %s (id %s). Bot=@%s Group=%s Models: tasks=%s routine=%s",
             owner, me.id, cfg.bot_username, getattr(group, "title", None), cfg.task_model, cfg.model)
    if not state.get("announced"):
        await tg.notify_owner(
            f"Online. Watching @{cfg.bot_username}" +
            (f" and group '{group.title}'" if group else " (no P2 group set yet)") +
            f". Routine /games check every {cfg.games_check_hours:g}h. I'll log every action here.")
        state["announced"] = True
        save_state(cfg, state)

    asyncio.create_task(worker())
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
