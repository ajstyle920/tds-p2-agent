"""Runs the real agent.main.main() against a fake Telegram (no network) and drives it like the owner would:
Saved Messages commands, pause/resume, the nightly live test, the morning summary and the 2-minute sweep."""
import asyncio
import datetime as _dt
import json
from types import SimpleNamespace

import pytest

from tests.test_handlers import AWAKE_13, TEST_13

UTC = _dt.timezone.utc
ME, BOT, GROUP = 1, 2, 3
GAMES_EMPTY = ("Total marks earned: 1.2\n\nParticipation Guess 3 · 0.5 marks\nAttempted · locked\n")


class Msg:
    def __init__(self, mid, chat, text, out, sender):
        self.id, self.chat, self.message, self.out, self.sender_id = mid, chat, text, out, sender
        self.date = _dt.datetime.now(UTC)
        self.edit_date = self.reply_to_msg_id = self.file = self.buttons = None

    @property
    def raw_text(self):
        return self.message


class FakeClient:
    """Just enough of Telethon for agent.main: three chats, event handlers, a scripted @tdsiitmbot."""
    world = None

    def __init__(self, *a, **k):
        FakeClient.world = self
        self.chats = {ME: [], BOT: [], GROUP: []}
        self.handlers = []
        self.next_id = 100
        self.done = asyncio.Event()
        self.ents = {"me": SimpleNamespace(id=ME, first_name="Altaf", phone="919999999999", username="altaf"),
                     "tdsiitmbot": SimpleNamespace(id=BOT, first_name="TDS", username="tdsiitmbot"),
                     GROUP: SimpleNamespace(id=GROUP, title="tds")}

    # -- connection
    async def connect(self):
        return True

    async def is_user_authorized(self):
        return True

    async def get_me(self):
        return self.ents["me"]

    async def get_entity(self, x):
        if x in self.ents:
            return self.ents[x]
        raise ValueError(f"no entity {x}")

    async def run_until_disconnected(self):
        await self.done.wait()

    def on(self, builder):
        def deco(fn):
            self.handlers.append((builder, fn))
            return fn
        return deco

    # -- messages
    def _cid(self, ent):
        if ent == "me":
            return ME
        return ent if isinstance(ent, int) else ent.id

    def _add(self, chat, text, out, sender, fire=True):
        self.next_id += 1
        m = Msg(self.next_id, chat, text, out, sender)
        self.chats[chat].append(m)
        if fire:
            asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(self._fire(m)))
        return m

    async def _fire(self, m):
        from telethon import events
        for b, fn in self.handlers:
            if isinstance(b, events.MessageEdited):
                continue
            ids = [self._cid(c) for c in (b.chats or [])]
            if ids and m.chat not in ids:
                continue
            if b.pattern and not b.pattern(m.message or ""):
                continue
            if getattr(b, "incoming", None) and m.out:
                continue
            ev = SimpleNamespace(out=m.out, chat_id=m.chat, is_private=m.chat != GROUP, sender_id=m.sender_id,
                                 id=m.id, raw_text=m.message, date=m.date, edit_date=None)
            await fn(ev)

    async def send_message(self, ent, text, reply_to=None):
        chat = self._cid(ent)
        m = self._add(chat, text, True, ME, fire=(chat == ME))
        if chat == BOT:
            asyncio.get_running_loop().call_later(0.3, self._bot_reply, text)
        return m

    def _bot_reply(self, text):
        t = text.strip()
        if t == "/test_agent":
            self._add(BOT, TEST_13, False, BOT)
        elif t.startswith("/test_agent "):
            self._add(BOT, "Correct. Your agent can receive a task and send a correct answer.", False, BOT)
        elif t.startswith("/answer awake-"):
            self._add(BOT, "Correct. Your human can keep sleeping. 0 marks; completed!", False, BOT)
        elif t == "/games":
            self._add(BOT, GAMES_EMPTY, False, BOT)

    async def get_messages(self, ent, limit=20, min_id=None, ids=None):
        msgs = self.chats[self._cid(ent)]
        if ids is not None:
            return next((m for m in msgs if m.id == ids), None)
        if min_id is not None:
            msgs = [m for m in msgs if m.id > min_id]
        return list(reversed(msgs))[:limit]

    # -- test helpers
    def owner_types(self, text):
        self._add(ME, text, True, ME)

    def notes(self):
        return [m.message for m in self.chats[ME] if (m.message or "").startswith("🤖")]


@pytest.fixture
def agent_env(tmp_path, monkeypatch):
    import agent.main as M
    from agent import config as config_mod
    from agent.budget import Budget
    from tests.test_agent import make_cfg
    cfg = make_cfg(tmp_path)
    cfg.group = str(GROUP)
    cfg.fallback_api_key = ""
    monkeypatch.setattr(config_mod, "load", lambda *a, **k: cfg)
    monkeypatch.setattr(M, "TelegramClient", FakeClient)
    monkeypatch.setattr(M, "setup_logging", lambda c: c.data_dir.mkdir(parents=True, exist_ok=True))

    async def status_line(self):
        return "AI Pipe $0.50 left"

    async def pick(self, kind):
        return None
    monkeypatch.setattr(Budget, "status_line", status_line)
    monkeypatch.setattr(Budget, "pick", pick)

    class FixedDT(_dt.datetime):          # 08:05 IST: after the self-test time and inside the morning window
        @classmethod
        def now(cls, tz=None):
            t = _dt.datetime(2026, 12, 19, 2, 35, tzinfo=UTC)
            return t.astimezone(tz) if tz else t.replace(tzinfo=None)
    monkeypatch.setattr(M, "datetime", FixedDT)
    monkeypatch.setenv("GA6_ENABLED", "0")
    monkeypatch.setenv("SELFTEST_TIME", "08:00")
    monkeypatch.setenv("SWEEP_SECONDS", "4")
    return M, cfg


async def until(cond, timeout=40.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if cond():
            return True
        await asyncio.sleep(0.25)
    return False


def test_main_end_to_end(agent_env):
    M, cfg = agent_env

    async def scenario():
        task = asyncio.ensure_future(M.main())
        assert await until(lambda: FakeClient.world is not None and any("Upgraded (v4)" in n
                                                                         for n in FakeClient.world.notes()))
        w = FakeClient.world
        notes = w.notes

        # 1. the nightly live test fires (it's past SELFTEST_TIME) and passes through the REAL pipeline
        assert await until(lambda: any("Live test PASSED" in n for n in notes()))
        bot_out = [m.message for m in w.chats[BOT] if m.out]
        assert "/test_agent" in bot_out and any(x.startswith("/test_agent ") and len(x) == 52 for x in bot_out)

        # 2. morning summary (fake clock says 08:05 IST)
        assert await until(lambda: any("Good morning" in n for n in notes()))
        assert sum("Good morning" in n for n in notes()) == 1      # once per day

        # 3. commands
        w.owner_types("!status")
        assert await until(lambda: any("📊 Status: ▶️ running" in n for n in notes()))
        w.owner_types("!stop")
        assert await until(lambda: any("⏸ Paused" in n for n in notes()))
        assert json.loads(cfg.state_path.read_text())["paused"] is True
        w.owner_types("!selftest")
        assert await until(lambda: any("I'm paused; send !resume first" in n for n in notes()))
        # a task that arrives while paused is NOT answered
        before = len([m for m in w.chats[BOT] if m.out])
        w._add(BOT, AWAKE_13, False, BOT)
        await asyncio.sleep(6)
        assert len([m for m in w.chats[BOT] if m.out]) == before
        w.owner_types("!resume")
        assert await until(lambda: any("▶️ Resumed" in n for n in notes()))
        w.owner_types("!help")
        assert await until(lambda: any("!selftest  ask the bot" in n for n in notes()))

        # 4. a bot message whose live event Telegram dropped is found by the sweep and answered
        w._add(BOT, AWAKE_13.replace("awake-995b75d7df", "awake-1111111111"), False, BOT, fire=False)
        assert await until(lambda: any(m.out and m.message.startswith("/answer awake-1111111111 ")
                                       for m in w.chats[BOT]), timeout=30)
        assert await until(lambda: any("awake-1111111111" in n and "✅" in n for n in notes()))
        n_answers = sum(1 for m in w.chats[BOT] if m.out and m.message.startswith("/answer awake-1111111111"))
        await asyncio.sleep(6)   # more sweeps: never answered twice
        assert sum(1 for m in w.chats[BOT] if m.out and m.message.startswith("/answer awake-1111111111")) == n_answers == 1

        w.owner_types("!summary")
        assert await until(lambda: any("last 24 h" in n and "awake-1111111111" in n for n in notes()))

        if __import__("os").environ.get("SHOW_NOTES"):
            print("\n=====\n".join(notes()))
        w.done.set()
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    asyncio.run(asyncio.wait_for(scenario(), 150))
