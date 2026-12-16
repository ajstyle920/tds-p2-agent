"""Offline tests: fake Telegram + scripted model. Run: python -m pytest -q"""
import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from agent.brain import Brain
from agent.config import Config
from agent.tools import Guard, Tools


def make_cfg(tmp: Path) -> Config:
    return Config(api_id=1, api_hash="hash_SECRET_123456", llm_base_url="x", llm_api_key="tok_SECRET_abcdef",
                  model="gpt-4.1-mini", task_model="gpt-5.4-mini", ga6_model="gpt-5.5", bot_username="tdsiitmbot", group="1", data_dir=tmp / "data",
                  work_dir=tmp / "work", games_check_hours=3, max_steps=10,
                  max_sends_per_run=5, group_sends_per_hour=2)


class FakeTG:
    def __init__(self):
        self.entities = {"bot": object(), "group": object()}
        self.sent = []
        self.notified = []
        self.last_seen = {"bot": 0, "group": 0}
        self.bot_msgs = ["#10 TDS IITM: Agent, are you awake? (0 marks) Send /answer awake-abc123 HASH"]
        self.active = False
        self.latest = (10, "Agent, are you awake? (0 marks)\nYour human should be asleep. Send /answer awake-abc123 HASH")
        self.texts = {}

    async def owner_active(self, minutes=30):
        return self.active

    async def latest_incoming(self, chat="bot"):
        return self.latest

    async def message_text(self, chat, message_id):
        return self.texts.get(message_id, "")

    async def read(self, chat, limit=20):
        return "\n".join(self.bot_msgs) if chat == "bot" else "#5 Ayaz: hi"

    async def latest_id(self, chat):
        return 10 + len(self.sent)

    async def send(self, chat, text, reply_to=None):
        self.sent.append((chat, text, reply_to))
        return 100 + len(self.sent)

    async def wait_new(self, chat, after_id, timeout=20, settle=3):
        if chat == "bot":
            return "#200 TDS IITM: Correct. Your human can keep sleeping."
        return "(no reply yet)"

    async def click(self, chat, message_id, button_text):
        return "clicked"

    async def download(self, chat, message_id, dest):
        return "Saved"

    async def notify_owner(self, text):
        self.notified.append(text)


def tool_call(name, args, i=0):
    return NS(id=f"c{i}", function=NS(name=name, arguments=json.dumps(args)))


class ScriptedLLM:
    """Returns a fixed sequence of assistant turns."""
    def __init__(self, turns):
        self.turns = list(turns)
        self.seen = []
        self.chat = NS(completions=NS(create=self.create))

    def create(self, **kw):
        self.seen.append(list(kw["messages"]))
        self.kwargs = kw
        calls = self.turns.pop(0)
        msg = NS(content="", tool_calls=calls or None)
        return NS(choices=[NS(message=msg)])


def test_full_run_computes_submits_and_verifies(tmp_path):
    cfg = make_cfg(tmp_path)
    tg = FakeTG()
    state = {}
    llm = ScriptedLLM([
        [tool_call("run_python", {"code": "print(350*2)"}, 1)],
        [tool_call("send_message", {"chat": "bot", "text": "/answer awake-abc123 700"}, 2)],
        [tool_call("save_note", {"note": "participation-3 answered 700"}, 3),
         tool_call("finish", {"summary": "Answered awake with 700."}, 4)],
    ])
    brain = Brain(cfg, tg, llm, lambda: Guard(cfg, state, "+91 98765 43210"), "Altaf")
    cfg.data_dir.mkdir(parents=True)
    from agent.scope import Scope
    sc = Scope(kind="question", key="awake-abc123", title="Agent, are you awake?", text=tg.latest[1], start_msg_id=10)
    result = asyncio.run(brain.run("test", scope=sc))
    assert result["summary"] == "Answered awake with 700."
    assert tg.sent == [("bot", "/answer awake-abc123 700", None)]
    # python ran and its output was fed back to the model
    tool_msgs = [m for m in llm.seen[1] if m["role"] == "tool"]
    assert "700" in tool_msgs[0]["content"] and "exit code 0" in tool_msgs[0]["content"]
    # the bot's confirmation was fed back for verification
    assert "Correct" in [m for m in llm.seen[2] if m["role"] == "tool"][-1]["content"]
    assert "participation-3 answered 700" in cfg.notes_path.read_text()
    # notes are shown on the next run's system prompt
    llm2 = ScriptedLLM([[tool_call("finish", {"summary": "nothing"})]])
    asyncio.run(Brain(cfg, tg, llm2, lambda: Guard(cfg, state), "Altaf").run("again"))
    assert "participation-3 answered 700" in llm2.seen[0][0]["content"]


@pytest.mark.parametrize("text,blocked", [
    ("my token is tok_SECRET_abcdef", True),
    ("hash_SECRET_123456", True),
    ("call me on 9876543210", True),
    ("here's my telegram code 12345", True),
    ("sending telegram.session file", True),
    ("0.5 Ayaz did most of the work", False),
    ("/answer participation-2 650", False),
])
def test_guard_blocks_secrets(tmp_path, text, blocked):
    g = Guard(make_cfg(tmp_path), {}, "+91 98765 43210")
    assert (g.check_outgoing("bot", text) is not None) == blocked


def test_group_rate_limit_and_per_run_cap(tmp_path):
    cfg = make_cfg(tmp_path)
    state = {}
    g = Guard(cfg, state)
    for _ in range(2):
        assert g.check_outgoing("group", "ok") is None
        g.record_send("group")
    assert "group message limit" in g.check_outgoing("group", "ok")
    assert g.check_outgoing("bot", "ok") is None  # bot not limited hourly
    for _ in range(3):
        g.record_send("bot")
    assert "per run" in g.check_outgoing("bot", "ok")
    # old sends expire
    state["group_sends"] = [time.time() - 4000] * 5
    assert Guard(cfg, state).check_outgoing("group", "ok") is None


def test_blocked_send_never_reaches_telegram(tmp_path):
    cfg = make_cfg(tmp_path)
    tg = FakeTG()
    tools = Tools(cfg, tg, Guard(cfg, {}), cfg.notes_path)
    out = asyncio.run(tools.dispatch("send_message", {"chat": "group", "text": "token tok_SECRET_abcdef"}))
    assert out.startswith("Blocked") and tg.sent == []


def test_tool_errors_are_reported_not_raised(tmp_path):
    cfg = make_cfg(tmp_path)
    tools = Tools(cfg, FakeTG(), Guard(cfg, {}), cfg.notes_path)
    assert "Unknown tool" in asyncio.run(tools.dispatch("nope", {}))
    assert "Bad arguments" in asyncio.run(tools.dispatch("send_message", {"oops": 1}))
    out = asyncio.run(tools.dispatch("run_python", {"code": "raise ValueError('boom')"}))
    assert "exit code 1" in out and "boom" in out
    out = asyncio.run(tools.dispatch("run_shell", {"command": "sleep 10", "timeout": 1}))
    assert "Timed out" in out


def test_sandbox_env_has_no_telegram_secrets(tmp_path):
    cfg = make_cfg(tmp_path)
    tools = Tools(cfg, FakeTG(), Guard(cfg, {}), cfg.notes_path)
    out = asyncio.run(tools.dispatch("run_shell", {"command": "env"}))
    assert "hash_SECRET_123456" not in out
    assert "TELEGRAM" not in out


def test_step_limit(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.max_steps = 3
    cfg.data_dir.mkdir(parents=True)
    llm = ScriptedLLM([[tool_call("read_chat", {"chat": "bot"})]] * 3)
    r = asyncio.run(Brain(cfg, FakeTG(), llm, lambda: Guard(cfg, {}), "A").run("t"))
    assert "Stopped after 3 steps" in r["summary"]


def test_telegram_io_formatting_and_waiting():
    from datetime import datetime, timezone
    from agent.telegram_io import TelegramIO

    def msg(i, sender, text, buttons=None, reply=None):
        return NS(id=i, sender_id=sender, date=datetime(2026, 12, 12, 9, 47, tzinfo=timezone.utc),
                  reply_to_msg_id=reply, edit_date=None, message=text, file=None,
                  buttons=buttons, get_sender=lambda: _sender(sender))

    async def _sender(sid):
        return NS(username="tdsiitmbot" if sid == 2 else None, first_name="Ayaz", last_name="")

    store = [msg(11, 2, "Reply to this message to submit.", [[NS(text="Back to games")]]),
             msg(10, 1, "/games")]

    class Client:
        async def get_messages(self, ent, limit=20, min_id=0, ids=None):
            return [m for m in store if m.id > min_id][:limit]

    tg = TelegramIO(Client(), object(), object(), NS(id=1))
    out = asyncio.run(tg.read("bot", 5))
    assert out.index("#10") < out.index("#11")          # oldest first
    assert "ME:" in out and "@tdsiitmbot" in out
    assert "[Back to games]" in out and "15:17 IST" in out
    assert tg.last_seen["bot"] == 11
    store.insert(0, msg(12, 2, "Guess recorded: 650."))
    got = asyncio.run(tg.wait_new("bot", 11, timeout=6, settle=0))
    assert "Guess recorded" in got and "#11" not in got
    with pytest.raises(ValueError):
        tg.entity("me")


def test_model_specific_params(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.data_dir.mkdir(parents=True)
    llm = ScriptedLLM([[tool_call("finish", {"summary": "x"})], [tool_call("finish", {"summary": "y"})]])
    b = Brain(cfg, FakeTG(), llm, lambda: Guard(cfg, {}), "A")
    r = asyncio.run(b.run("t", "gpt-5.4-mini"))
    assert r["model"] == "gpt-5.4-mini" and "reasoning_effort" not in llm.kwargs and "temperature" not in llm.kwargs
    asyncio.run(b.run("t"))
    assert llm.kwargs["model"] == "gpt-4.1-mini" and llm.kwargs["temperature"] == 0.2


def test_falls_back_when_strong_model_rejects(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.data_dir.mkdir(parents=True)

    class Bad(Exception):
        status_code = 400

    class LLM:
        def __init__(self):
            self.models = []
            self.chat = NS(completions=NS(create=self.create))

        def create(self, **kw):
            self.models.append(kw["model"])
            if kw["model"] == "gpt-5.4-mini":
                raise Bad("not supported")
            return NS(choices=[NS(message=NS(content="", tool_calls=[tool_call("finish", {"summary": "ok"})]))])

    llm = LLM()
    r = asyncio.run(Brain(cfg, FakeTG(), llm, lambda: Guard(cfg, {}), "A").run("t", "gpt-5.4-mini"))
    assert r["summary"] == "ok" and r["model"] == "gpt-4.1-mini"
    assert llm.models == ["gpt-5.4-mini", "gpt-4.1-mini"]


def test_fallback_chain_from_ga6_model(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.data_dir.mkdir(parents=True)

    class Bad(Exception):
        status_code = 400

    class LLM:
        def __init__(self):
            self.models = []
            self.chat = NS(completions=NS(create=self.create))

        def create(self, **kw):
            self.models.append(kw["model"])
            if kw["model"] in ("gpt-5.5", "gpt-5.4-mini"):
                raise Bad("nope")
            return NS(choices=[NS(message=NS(content="", tool_calls=[tool_call("finish", {"summary": "ok"})]))])

    llm = LLM()
    r = asyncio.run(Brain(cfg, FakeTG(), llm, lambda: Guard(cfg, {}), "A").run("t", "gpt-5.5"))
    assert llm.models == ["gpt-5.5", "gpt-5.4-mini", "gpt-4.1-mini"] and r["model"] == "gpt-4.1-mini"
