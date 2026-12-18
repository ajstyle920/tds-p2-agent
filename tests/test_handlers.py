"""Code handlers (no LLM), replayed on the real bot messages of 12-17 Dec."""
import asyncio
import time
from datetime import datetime

from agent import scope as S
from agent.budget import Budget
from agent.handlers import Handlers, blob_hash, fragments_in, parse_blob_task, parse_relay

IST = S.IST

AWAKE_13 = """Agent, are you awake? (0 marks)

Your human should be asleep. Create a temporary Git repository. Write awake.txt containing exactly the following line (no trailing newline):

The moon has filed a bug report. 28BEFFBD9671

Commit it. Reply with the 40-character Git blob hash and, optionally, a two-line poem. Deadline: 13 Dec, 05:56 am IST
/answer awake-995b75d7df HASH

Reply to this message to submit to awake-995b75d7df. [T6IolACQ0gE74G75bZXiMw]"""

TEST_13 = """Agent test (0 marks). Write this exact line to a file without a newline:

Practice task UvntMtbyifFVDiPp

Run git hash-object on the file. Send /test_agent HASH within 10 minutes. Replace HASH with the result."""

RELAY_17 = """Each of the three members must open this question in a private chat with me, share their own numbered fragment with their P2 group, then each submit all three fragments in numerical order here. Format: 1st-2nd-3rd. All three must answer correctly in the same trio before the deadline. You can earn at most 1 mark in total for Agent Relay. Deadline: 17 Dec, 06:00 am IST.

Your fragment 2: EF5D43AB3792
Share it with your group, not your sign-in details.

Group answers:
Ayaz: No answer yet
Altaf Jawed: No answer yet
看喔竹耶: No answer yet
In your P2 group: /open@tdsiitmbot relay-d7d8c9650f
/answer@tdsiitmbot relay-d7d8c9650f FRAGMENTS
GA6: open https://exam.sanand.workers.dev/tds-2026-09-ga6 for the chart challenge."""

TEAMMATE_1 = ("Agent Relay is open in the bot — check your private chat with it. My fragment 1 is 3611BF250BEB. "
              "Post your fragment 2 and fragment 3 here so we can all submit the trio. Deadline 6 AM today.")


def at(day, h, m=0):
    return datetime(2026, 12, day, h, m, tzinfo=IST)


# ------------------------------------------------------------------ hashes the bot already confirmed

def test_blob_hash_matches_answers_the_bot_confirmed():
    assert blob_hash("The moon has filed a bug report. 28BEFFBD9671") == "e4e364698ca4df341073b1c96a58f2c133204ac6"
    assert blob_hash("Practice task UvntMtbyifFVDiPp") == "4b1ba65db37c5114d1acd310c65d0439a3180e55"
    assert blob_hash("Practice task mDsL1WPbVMx7tvlx") == "0b261daf1a9d755d92db7c3fb85e43e5752ffbea"


def test_parse_awake_and_test():
    a = parse_blob_task(AWAKE_13)
    assert a == {"kind": "awake", "line": "The moon has filed a bug report. 28BEFFBD9671", "qid": "awake-995b75d7df",
                 "newline": False}
    t = parse_blob_task(TEST_13)
    assert t["kind"] == "test" and t["line"] == "Practice task UvntMtbyifFVDiPp"
    # formatted the way TelegramIO.click/format shows it
    assert parse_blob_task("#1 [17 Dec 03:03 IST] @tdsiitmbot:\n" + AWAKE_13 + "\n  buttons: [Games]")["qid"] == "awake-995b75d7df"
    assert parse_blob_task(RELAY_17) is None


# ------------------------------------------------------------------ relay parsing / scope

def test_parse_relay():
    r = parse_relay(RELAY_17, at(17, 3, 10))
    assert r["id"] == "relay-d7d8c9650f" and r["n"] == 3 and r["my_n"] == 2 and r["mine"] == "EF5D43AB3792"
    assert datetime.fromtimestamp(r["deadline"], IST) == at(17, 6, 0)


def test_teammate_fragments():
    assert fragments_in(TEAMMATE_1, 3) == {"1": "3611BF250BEB"}
    assert fragments_in("fragment 3: 0A1B2C3D4E5F", 3) == {"3": "0A1B2C3D4E5F"}
    assert fragments_in("3611BF250BEB-EF5D43AB3792-0A1B2C3D4E5F", 3) == {
        "1": "3611BF250BEB", "2": "EF5D43AB3792", "3": "0A1B2C3D4E5F"}
    assert fragments_in("Relay closes at 6 AM and we still need fragments 2 and 3 in this group.", 3) == {}


def test_relay_message_is_a_question_and_in_scope():
    assert S.is_question(RELAY_17)
    v = S.classify(RELAY_17, at(17, 3, 10))
    assert v.in_scope and v.key == "relay-d7d8c9650f" and v.title == "Agent Relay"


def test_guard_allows_bot_mention_commands_for_this_question():
    from agent.tools import Guard
    from tests.test_agent import make_cfg
    import tempfile
    from pathlib import Path
    cfg = make_cfg(Path(tempfile.mkdtemp()))
    g = Guard(cfg, {}, scope=S.Scope(kind="question", key="relay-d7d8c9650f", text=RELAY_17, allow_group=True))
    assert g.check_scope_send("group", "/answer@tdsiitmbot relay-d7d8c9650f A-B-C", 0, "") is None
    assert g.check_scope_send("group", "/open@tdsiitmbot relay-d7d8c9650f", 0, "") is None
    assert g.check_scope_send("group", "/answer@tdsiitmbot participation-3 700 10", 0, "").startswith("Blocked")


# ------------------------------------------------------------------ handlers end to end with a fake Telegram

class FakeTG:
    def __init__(self, group_msgs=None, bot_reply="Correct. Your answer is recorded."):
        self.sent = []
        self.notes = []
        self.group = list(group_msgs or [])   # (sent_by_me, text), newest first
        self.bot_reply = bot_reply
        self.n = 100

    async def latest_id(self, chat):
        return self.n

    async def send(self, chat, text, reply_to=None):
        self.n += 1
        self.sent.append((chat, text))
        if chat == "group":
            self.group.insert(0, (True, text, True))
        return self.n

    async def wait_new(self, chat, after, timeout=20):
        return self.bot_reply

    async def recent(self, chat, limit=50):
        return [(m, t) for m, t, *_ in self.group]

    async def recent_full(self, chat, limit=80):
        now = time.time()
        out = []
        for i, g in enumerate(self.group):     # newest first; each post 1 s older than the one above
            me, text = g[0], g[1]
            agent = g[2] if len(g) > 2 else me
            out.append({"id": 1000 - i, "me": me, "agent": agent, "text": text, "ts": now - i})
        return out

    async def notify_owner(self, text):
        self.notes.append(text)


def go(c):
    return asyncio.run(c)


def test_awake_is_answered_in_code():
    tg, state = FakeTG(), {}
    h = Handlers(state, tg, lambda: None, "Altaf")
    assert go(h.try_handle(AWAKE_13, at(13, 2, 57)))
    assert tg.sent == [("bot", "/answer awake-995b75d7df e4e364698ca4df341073b1c96a58f2c133204ac6")]
    assert state["handled"]["awake-995b75d7df"]["status"] == "done"
    go(h.try_handle(AWAKE_13, at(13, 2, 58)))           # same question again: not re-sent
    assert len(tg.sent) == 1


def test_test_agent_is_answered_in_code():
    tg = FakeTG(bot_reply="Correct. Your agent can receive a task and send a correct answer.")
    h = Handlers({}, tg, lambda: None)
    assert go(h.try_handle(TEST_13, at(13, 0, 52)))
    assert tg.sent == [("bot", "/test_agent 4b1ba65db37c5114d1acd310c65d0439a3180e55")]


def test_relay_posts_fragment_waits_then_submits(monkeypatch):
    now = at(17, 3, 10).timestamp()
    monkeypatch.setattr(time, "time", lambda: now)
    tg, state = FakeTG(group_msgs=[(False, TEAMMATE_1)]), {}
    h = Handlers(state, tg, lambda: None, "Altaf")
    assert go(h.try_handle(RELAY_17, at(17, 3, 10)))
    # posted my fragment, didn't submit (fragment 3 missing)
    assert len(tg.sent) == 1 and tg.sent[0][0] == "group" and "fragment 2 is EF5D43AB3792" in tg.sent[0][1]
    assert h.relay_active() and h.missing("relay-d7d8c9650f") == [3]
    # ticks don't re-post
    go(h.tick_all())
    assert len(tg.sent) == 1
    # 80 minutes before the deadline: one reminder
    now = at(17, 4, 40).timestamp()
    go(h.tick_all())
    assert len(tg.sent) == 2 and "missing fragment 3" in tg.sent[1][1]
    go(h.tick_all())
    assert len(tg.sent) == 2
    # third member posts; next tick submits the trio and tells the group
    tg.group.insert(0, (False, "fragment 3: 0A1B2C3D4E5F"))
    go(h.tick_all())
    assert ("bot", "/answer relay-d7d8c9650f 3611BF250BEB-EF5D43AB3792-0A1B2C3D4E5F") in tg.sent
    assert tg.sent[-1][0] == "group" and "Submitted" in tg.sent[-1][1]
    assert not h.relay_active()


def test_relay_falls_back_to_group_answer_when_private_not_confirmed(monkeypatch):
    now = at(17, 3, 10).timestamp()
    monkeypatch.setattr(time, "time", lambda: now)
    tg = FakeTG(group_msgs=[(False, TEAMMATE_1), (False, "my fragment 3 is 0A1B2C3D4E5F")],
                bot_reply="Open a question from Games before sending an answer.")
    state = {}
    h = Handlers(state, tg, lambda: None, "Altaf")
    go(h.try_handle(RELAY_17, at(17, 3, 10)))
    texts = [t for _, t in tg.sent]
    assert "/answer relay-d7d8c9650f 3611BF250BEB-EF5D43AB3792-0A1B2C3D4E5F" in texts
    assert "/answer@tdsiitmbot relay-d7d8c9650f 3611BF250BEB-EF5D43AB3792-0A1B2C3D4E5F" in texts
    assert state["handled"]["relay-d7d8c9650f"]["status"] == "unconfirmed"
    assert any("didn't confirm" in n for n in tg.notes)


def test_dispatcher_sends_relay_to_handlers_even_in_daytime(monkeypatch):
    from agent.dispatch import Dispatcher
    monkeypatch.setattr(time, "time", lambda: at(17, 14, 0).timestamp())
    tg = FakeTG(group_msgs=[])
    tg.last_seen = {"bot": 0, "group": 0}
    state = {}
    runs = []

    async def run(*a, **k):
        runs.append(a)
    h = Handlers(state, tg, lambda: None, "Altaf")
    d = Dispatcher(state, tg, run, lambda: None, None, "m", handlers=h, owner="Altaf")
    go(d.handle_incoming([("bot", 5, RELAY_17.replace("17 Dec, 06:00 am", "18 Dec, 06:00 am"), at(17, 14, 0))]))
    assert runs == [] and tg.sent and tg.sent[0][0] == "group"


# ------------------------------------------------------------------ budget

class Cfg:
    llm_base_url = "https://aipipe.org/openai/v1"
    llm_api_key = "x"
    task_model = "gpt-5.4-mini"
    model = "gpt-4.1-mini"
    fallback_model = "gemini-2.5-flash"
    fallback_api_key = "k"


def test_budget_keeps_aipipe_for_p2_and_sends_ga6_to_backup():
    b = Budget(Cfg())
    b._left, b._at = 1.5, time.time()
    assert go(b.pick("ga6")) == ("fallback", "gemini-2.5-flash")  # Cfg has no ga6 list -> fallback list
    assert go(b.pick("p2")) == ("aipipe", "gpt-5.4-mini")
    b.mark_exhausted()
    assert go(b.pick("p2")) == ("fallback", "gemini-2.5-flash")
    c = Cfg()
    c.fallback_api_key = ""
    b2 = Budget(c)
    b2._left, b2._at = 0.5, time.time()
    assert go(b2.pick("ga6")) is None          # never eats P2's reserve
    b2._left = 1.0
    assert go(b2.pick("ga6")) == ("aipipe", "gpt-5.4-mini")


def test_brain_switches_to_backup_on_aipipe_429():
    from agent.brain import Brain
    from agent.tools import Guard
    from tests.test_agent import FakeTG as BTG, make_cfg
    import tempfile
    from pathlib import Path
    cfg = make_cfg(Path(tempfile.mkdtemp()))
    cfg.fallback_api_key = "k"

    class E(Exception):
        status_code = 429

    class Dead:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    raise E("Error code: 429 - Usage $2.03 / $2 in 7 days")

    class Msg:
        content = "done"
        tool_calls = None

    class Resp:
        choices = [type("C", (), {"message": Msg()})()]

    seen = []

    class Good:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    seen.append(kw["model"])
                    assert "parallel_tool_calls" not in kw
                    return Resp()

    r = asyncio.run(Brain(cfg, BTG(), Dead(), lambda: Guard(cfg, {}), "A", fallback=Good()).run("t", "gpt-5.4-mini"))
    assert r["provider"] == "fallback" and seen == ["gemini-3.5-flash-lite"]


def test_brain_steps_through_backup_models_when_one_is_retired():
    from agent.brain import Brain
    from agent.tools import Guard
    from tests.test_agent import FakeTG as BTG, make_cfg
    import tempfile
    from pathlib import Path
    cfg = make_cfg(Path(tempfile.mkdtemp()))
    cfg.fallback_api_key = "k"
    cfg.fallback_model = "gemini-2.5-flash,gemini-3.5-flash"

    class Gone(Exception):
        status_code = 404

    class Msg:
        content = "done"
        tool_calls = None

    class Resp:
        choices = [type("C", (), {"message": Msg()})()]

    seen = []

    class FB:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    seen.append(kw["model"])
                    if kw["model"] == "gemini-2.5-flash":
                        raise Gone("This model models/gemini-2.5-flash is no longer available to new users.")
                    return Resp()

    r = asyncio.run(Brain(cfg, BTG(), None, lambda: Guard(cfg, {}), "A", fallback=FB()).run(
        "t", "x", provider="fallback"))
    assert seen == ["gemini-2.5-flash", "gemini-3.5-flash"] and r["model"] == "gemini-3.5-flash"


def test_brain_moves_on_when_backup_model_is_overloaded():
    from agent.brain import Brain
    from agent.tools import Guard
    from tests.test_agent import FakeTG as BTG, make_cfg
    import tempfile
    from pathlib import Path
    cfg = make_cfg(Path(tempfile.mkdtemp()))
    cfg.fallback_api_key = "k"

    class Busy(Exception):
        status_code = 503

    class Msg:
        content = "done"
        tool_calls = None

    class Resp:
        choices = [type("C", (), {"message": Msg()})()]

    seen = []

    class FB:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    seen.append(kw["model"])
                    if kw["model"] == "gemini-3.5-flash-lite":
                        raise Busy("Error code: 503")
                    return Resp()

    r = asyncio.run(Brain(cfg, BTG(), None, lambda: Guard(cfg, {}), "A", fallback=FB()).run(
        "t", "x", provider="fallback"))
    assert seen == ["gemini-3.5-flash-lite", "gemini-3.5-flash"] and r["model"] == "gemini-3.5-flash"


def test_gemini_thought_signatures_are_sent_back_and_stripped_for_openai():
    from agent.brain import Brain
    from agent.tools import Guard
    from tests.test_agent import FakeTG as BTG, make_cfg
    import tempfile
    from pathlib import Path
    cfg = make_cfg(Path(tempfile.mkdtemp()))
    cfg.fallback_api_key = "k"

    class Fn:
        name = "finish"
        arguments = '{"summary": "ok"}'

    class TC:
        id = "c1"
        type = "function"
        function = Fn()
        model_extra = {"extra_content": {"google": {"thought_signature": "SIG"}}}

    class Msg:
        content = ""
        tool_calls = [TC()]

    class Resp:
        choices = [type("C", (), {"message": Msg()})()]

    b = Brain(cfg, BTG(), None, lambda: Guard(cfg, {}), "A", fallback=None)
    hist = [{"role": "user", "content": "x"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c0", "type": "function", "function": {"name": "f", "arguments": "{}"}},
                {"id": "c1", "type": "function", "function": {"name": "g", "arguments": "{}"},
                 "extra_content": {"google": {"thought_signature": "SIG"}}}]}]
    b.provider = "fallback"
    calls = b._for_provider(hist)[1]["tool_calls"]
    assert calls[0]["extra_content"]["google"]["thought_signature"] == "skip_thought_signature_validator"
    assert calls[1]["extra_content"]["google"]["thought_signature"] == "SIG"
    b.provider = "aipipe"
    assert all("extra_content" not in c for c in b._for_provider(hist)[1]["tool_calls"])
    assert "extra_content" in hist[1]["tool_calls"][1]      # history itself untouched

    seen = []

    class FB:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    seen.append(kw["messages"])
                    return Resp()
    r = asyncio.run(Brain(cfg, BTG(), None, lambda: Guard(cfg, {}), "A", fallback=FB()).run(
        "t", "x", provider="fallback", include_telegram=False))
    assert r["summary"] == "ok"


def test_ga6_runs_use_their_own_strongest_first_model_list():
    from agent.brain import Brain
    from agent.tools import Guard
    from tests.test_agent import FakeTG as BTG, make_cfg
    import tempfile
    from pathlib import Path
    cfg = make_cfg(Path(tempfile.mkdtemp()))
    cfg.fallback_api_key = "k"

    class Msg:
        content = "done"
        tool_calls = None

    class Resp:
        choices = [type("C", (), {"message": Msg()})()]

    seen = []

    class FB:
        def __init__(self, tag):
            self.tag = tag
            outer = self

            class C:
                @staticmethod
                def create(**kw):
                    seen.append((outer.tag, kw["model"]))
                    return Resp()
            self.chat = type("Chat", (), {"completions": C})()

    b = Brain(cfg, BTG(), None, lambda: Guard(cfg, {}), "A", fallback=FB("p2"))
    asyncio.run(b.run("t", "x", provider="fallback", include_telegram=False,
                      fallback_models=cfg.ga6_fallback_model.split(","), fallback_client=FB("ga6")))
    asyncio.run(b.run("t", "x", provider="fallback", include_telegram=False))
    assert seen == [("ga6", "gemini-3.5-flash"), ("p2", "gemini-3.5-flash-lite")]


def test_relay_takes_a_teammates_fragment_from_a_private_chat_and_reposts_it(monkeypatch):
    now = at(17, 3, 10).timestamp()
    monkeypatch.setattr(time, "time", lambda: now)
    tg, state = FakeTG(group_msgs=[(False, TEAMMATE_1)]), {}
    tg.dm_entities = {"geekyayaz": object()}
    tg.dm_names = {"geekyayaz": "Ayaz"}
    dms = []

    async def recent_dm(name, limit=30):
        return list(dms)
    tg.recent_dm = recent_dm
    dm_out = []

    async def send_dm(name, text):
        dm_out.append((name, text))
        return 1
    tg.send_dm = send_dm
    h = Handlers(state, tg, lambda: None, "Altaf")
    go(h.try_handle(RELAY_17, at(17, 3, 10)))
    assert h.missing("relay-d7d8c9650f") == [3] and dm_out == []
    # Ayaz's bot DMs his fragment (and an old message from a previous relay, and a fake "fragment 2")
    dms[:] = [(False, "fragment 3: 0A1B2C3D4E5F", now - 60),
              (False, "fragment 2: FFFFFFFFFFFF", now - 30),
              (False, "fragment 3: 999999999999", now - 5 * 3600),
              (True, "fragment 3: 111111111111", now - 10)]
    go(h.tick_all())
    texts = [t for _, t in tg.sent]
    assert any(t.startswith("🤖 Ayaz's fragment 3: 0A1B2C3D4E5F") for t in texts)
    assert not any("FFFFFFFFFFFF" in t or "999999999999" in t or "111111111111" in t for t in texts[:-2])
    assert "/answer relay-d7d8c9650f 3611BF250BEB-EF5D43AB3792-0A1B2C3D4E5F" in texts
    assert dm_out == [("geekyayaz", "3611BF250BEB-EF5D43AB3792-0A1B2C3D4E5F")]   # Ayaz's agent gets the answer
    assert not h.relay_active()
    n = len(tg.sent)
    go(h.tick_all())                      # nothing more once submitted
    assert len(tg.sent) == n


def test_fake_telegram_without_dm_support_still_works(monkeypatch):
    now = at(17, 3, 10).timestamp()
    monkeypatch.setattr(time, "time", lambda: now)
    tg = FakeTG(group_msgs=[])
    h = Handlers({}, tg, lambda: None, "Altaf")
    assert go(h.try_handle(RELAY_17, at(17, 3, 10)))
