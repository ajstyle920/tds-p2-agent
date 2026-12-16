"""Scope rules and send guards, tested on REAL @tdsiitmbot texts from 13-16 Dec 2026."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pytest

from agent import scope as S
from agent.tools import Guard, Tools
from tests.test_agent import FakeTG, make_cfg

IST = ZoneInfo("Asia/Kolkata")


def at(day, hh, mm=0):
    return datetime(2026, 12, day, hh, mm, tzinfo=IST)


AWAKE = """Agent, are you awake? (0 marks)

Your human should be asleep. Create a temporary Git repository. Write awake.txt containing exactly the following line (no trailing newline):

The ducks have deployed to production. C81B2E67C529

Commit it. Reply with the 40-character Git blob hash of awake.txt:
/answer awake-b043e95f54 HASH"""

P3 = """Participation Guess 3 — 1 mark

How many students will play this game? In the previous two games, 606 and 649 students played.

This time, the rules are different. You can give up part of your mark in exchange for a larger margin of error.

Predict. Protect your mark"""

P3_CHECK = """Not submitted yet. Check your choice:

Prediction: 685 students
Insurance: ±50
If the actual count is 635–735: 0.50 marks
Any other count: 0 marks

One quick check: if 736 students play, how many marks would you earn? Reply 0.50 or 0."""

P3_LOCK = """Correct. 736 is outside your winning range 635–735, so you would earn 0.

🔒 Your insurance cannot be changed after you lock it. You can change your prediction later, but never your insurance.

Reply LOCK to lock ±50 insurance and submit 685. Or send a different prediction."""

P3_DONE = """✅ Prediction recorded and insurance locked.

Prediction: 685 students (you can change this)
🔒 Insurance: ±50 (locked, can never change)"""

TEST = """Agent test (0 marks). Write this exact line to a file without a newline:

Practice task bAtrZGYHtViyJjIr

Run git hash-object on the file. Send /test_agent HASH within 10 minutes. Replace HASH with the result."""

GAMES = """TDS 2026-09 Project 2

Total marks earned: 1.205

P2 group: tds · Registered

Participation Guess · 1 mark
Graded · 0.21 / 1

Participation Guess 3 · 1 mark
Not attempted · Predict by the end of Sunday, 20 December 2026 (India time).

Agent, are you awake? · 0 marks
Completed · 0 marks

Night Shift · 1 mark
Not attempted · Answer within 2 hours.

We will add new questions to Project 2 over time. Some questions will open at odd hours for a short time only. Set up your agent to work while you sleep."""


# ---------------- scope rules ----------------

@pytest.mark.parametrize("text,when,expected", [
    (AWAKE, at(15, 2, 55), True),            # night + "your human should be asleep"
    (AWAKE, at(15, 14, 0), True),            # daytime, but says human is offline
    (P3, at(16, 6, 11), False),              # arrived at night, but it's a Participation Guess
    (TEST, at(16, 12, 30), True),            # practice task, any time
    ("Quick Fix (1 mark)\nFix the bug and /answer quick-1 VALUE within 2 hours.", at(16, 14), True),
    ("Big Essay (1 mark)\nSubmit by the end of Sunday, 20 December 2026.", at(16, 14), False),
    ("Night Owl (1 mark)\nSubmit by the end of Sunday, 20 December 2026.", at(16, 2), False),  # multi-day beats night
    ("Night Owl (1 mark)\nSolve it and /answer owl-1 VALUE.", at(16, 2), True),
    ("Day Task (1 mark)\nSolve it and /answer day-1 VALUE.", at(16, 14), False),
    ("Morning Task (1 mark)\nAnswer by 9:30 AM.", at(16, 6), True),  # 3.5 h window
])
def test_classify(text, when, expected):
    v = S.classify(text, when)
    assert v.in_scope is expected, v.reason


def test_classify_details():
    v = S.classify(AWAKE, at(15, 2, 55))
    assert v.title == "Agent, are you awake?" and v.marks == "0" and v.key == "awake-b043e95f54"
    v = S.classify(P3, at(16, 6, 11))
    assert v.title == "Participation Guess 3" and v.marks == "1"


def test_deadlines():
    ref = at(16, 12)
    assert S.parse_deadline("Send it within 10 minutes", ref) == ref + timedelta(minutes=10)
    assert S.parse_deadline("Complete this by Tuesday, 8 December, EOD IST.", at(6, 12)) == at(8, 23, 59)
    assert S.parse_deadline("by the end of Sunday, 20 December 2026 (India time)", ref) == at(20, 23, 59)
    assert S.parse_deadline("Answer by 9:30 AM", at(16, 6)) == at(16, 9, 30)
    assert S.parse_deadline("closes at 5:57 AM", at(16, 2, 57)) == at(16, 5, 57)
    assert S.parse_deadline("no deadline mentioned", ref) is None


def test_is_question_and_games_items():
    assert S.is_question(AWAKE) and S.is_question(P3) and S.is_question(TEST)
    assert not S.is_question(P3_CHECK) and not S.is_question(GAMES) and not S.is_question(P3_DONE)
    assert S.is_question("New night task! Compute X and send /answer night-7 VALUE before 4 AM.")
    items = S.games_items(GAMES)
    names = [i["title"] for i in items]
    assert names == ["Participation Guess", "Participation Guess 3", "Agent, are you awake?", "Night Shift"]
    night = items[3]
    v = S.classify(f"{night['title']} · {night['marks']} mark\n{night['status']}", at(16, 14))
    assert v.in_scope  # 2-hour window
    p3 = items[1]
    assert not S.classify(f"{p3['title']} · {p3['marks']} mark\n{p3['status']}", at(16, 2)).in_scope


def test_reply_options_and_flow_state():
    assert S.reply_options(P3_CHECK) == ["0.50", "0"]
    assert S.reply_options(P3_LOCK) == ["LOCK"]
    assert S.reply_options(AWAKE) == []          # "Reply with the 40-character..." is free-form, not options
    assert S.flow_state(P3_CHECK) == "pending"
    assert S.flow_state(P3_LOCK) == "pending"    # "Correct." but still asks for LOCK
    assert S.flow_state(P3_DONE) == "done"
    assert S.flow_state("Correct. Your human can keep sleeping. 0 marks; completed!") == "done"
    assert S.flow_state("Open a question from Games before sending an answer.") == "pending"


# ---------------- send guards ----------------

def guard(tmp_path, scope):
    return Guard(make_cfg(tmp_path), {}, "", scope)


AWAKE_SCOPE = dict(kind="question", key="awake-b043e95f54", title="Agent, are you awake?", text=AWAKE, start_msg_id=938)


@pytest.mark.parametrize("text,latest,expect_ok", [
    ("/answer awake-b043e95f54 e3fc5aac87c4693572f90e10509d8610d297acd0", AWAKE, True),
    ("/answer participation-3 685 50", AWAKE, False),
    ("690 50", AWAKE, False),                 # bare numbers never, unless offered
    ("0.50", P3_CHECK, False),                # offered, but it's a Participation Guess flow
    ("LOCK", P3_LOCK, False),
    ("/answer other-q 5", AWAKE, False),      # not this question's id
    ("/games", AWAKE, True),
    ("/notifications off", AWAKE, False),
])
def test_scope_send_rules(tmp_path, text, latest, expect_ok):
    g = guard(tmp_path, S.Scope(**AWAKE_SCOPE))
    assert (g.check_scope_send("bot", text, 940, latest) is None) is expect_ok


def test_flow_replies_only_when_offered(tmp_path):
    flow_q = S.Scope(kind="question", key="night-shift", title="Night Shift", text="Night Shift (1 mark)",
                     start_msg_id=500)
    g = guard(tmp_path, flow_q)
    offered = "Not submitted yet. Your answer: 42. Check: is 42 even? Reply YES or NO."
    assert g.check_scope_send("bot", "YES", 501, offered) is not None   # agent hasn't sent anything yet
    flow_q.agent_acted = True
    assert g.check_scope_send("bot", "YES", 501, offered) is None
    assert g.check_scope_send("bot", "MAYBE", 501, offered) is not None
    assert g.check_scope_send("bot", "42", 501, "Thanks.") is not None
    assert g.check_scope_send("bot", "YES", 499, offered) is not None      # message older than the question
    assert g.check_scope_send("group", "hi", 501, offered) is not None      # group not involved


def test_no_scope_or_ga6_scope_blocks_telegram(tmp_path):
    assert guard(tmp_path, None).check_scope_send("bot", "/games", 1, "") is not None
    assert guard(tmp_path, S.Scope(kind="ga6")).check_scope_send("bot", "/games", 1, "") is not None


def test_practice_answer_allowed_only_for_practice(tmp_path):
    practice = S.Scope(kind="question", key="agent-test", title=TEST.splitlines()[0][:80], text=TEST,
                       start_msg_id=10, practice=True)
    assert guard(tmp_path, practice).check_scope_send("bot", "/test_agent " + "a" * 40, 11, TEST) is None
    assert guard(tmp_path, S.Scope(**AWAKE_SCOPE)).check_scope_send("bot", "/test_agent " + "a" * 40, 940, AWAKE) is not None


def test_click_rules(tmp_path):
    g = guard(tmp_path, S.Scope(**AWAKE_SCOPE))
    assert g.check_click("Open Participation Guess 3") is not None
    assert g.check_click("Play") is not None
    assert g.check_click("LOCK") is not None
    assert g.check_click("Back to games") is None
    assert g.check_click("Open Agent, are you awake?") is None


# ---------------- tools behaviour ----------------

def make_tools(tmp_path, tg, scope=S.Scope(**AWAKE_SCOPE)):
    cfg = make_cfg(tmp_path)
    return Tools(cfg, tg, Guard(cfg, {}, "", scope), cfg.notes_path)


def test_reply_to_is_dropped_unless_bot_asks(tmp_path):
    tg = FakeTG()
    tg.latest = (938, AWAKE)
    tg.texts = {938: AWAKE, 900: "Guess 2. Reply to this message to submit to x."}
    tools = make_tools(tmp_path, tg)
    out = asyncio.run(tools.dispatch("send_message", {"chat": "bot", "reply_to": 938,
                                                      "text": "/answer awake-b043e95f54 " + "e" * 40}))
    assert tg.sent[-1][2] is None and "plain message" in out
    tools.turn_sends = 0
    tools.guard.scope.text += "\n/answer x"
    asyncio.run(tools.dispatch("send_message", {"chat": "bot", "reply_to": 900, "text": "/answer x 1"}))
    assert tg.sent[-1][2] == 900   # this bot message literally asks for a reply


def test_one_message_per_turn_and_owner_active(tmp_path):
    tg = FakeTG()
    tg.latest = (938, AWAKE)
    tools = make_tools(tmp_path, tg)
    a = asyncio.run(tools.dispatch("send_message", {"chat": "bot", "text": "/games"}))
    b = asyncio.run(tools.dispatch("send_message", {"chat": "bot", "text": "/games"}))
    assert a.startswith("Sent") and b.startswith("Not sent: send one message at a time")
    tools.turn_sends = 0
    tg.active = True
    c = asyncio.run(tools.dispatch("send_message", {"chat": "bot", "text": "/games"}))
    assert "owner messaged the bot" in c and tools.blocked_by_owner and len(tg.sent) == 1
    d = asyncio.run(tools.dispatch("click_button", {"chat": "bot", "message_id": 1, "button_text": "Back to games"}))
    assert d.startswith("Not pressed")


def test_brain_stops_when_owner_active_and_disables_parallel_calls(tmp_path):
    from agent.brain import Brain
    from tests.test_agent import ScriptedLLM, tool_call
    cfg = make_cfg(tmp_path)
    cfg.data_dir.mkdir(parents=True)
    tg = FakeTG()
    tg.active = True
    llm = ScriptedLLM([[tool_call("send_message", {"chat": "bot", "text": "/games"}, 1)],
                       [tool_call("finish", {"summary": "should not get here"}, 2)]])
    r = asyncio.run(Brain(cfg, tg, llm, lambda: Guard(cfg, {}), "A").run("t", scope=S.Scope(**AWAKE_SCOPE)))
    assert r["owner_active"] and tg.sent == [] and len(llm.seen) == 1
    assert llm.kwargs["parallel_tool_calls"] is False


# ---------------- owner activity detection ----------------

def test_owner_active_detection():
    from agent.telegram_io import TelegramIO
    now = datetime.now(timezone.utc)

    def m(i, out, text, minutes_ago):
        return NS(id=i, out=out, message=text, date=now - timedelta(minutes=minutes_ago), sender_id=1 if out else 2)

    class Client:
        def __init__(self, msgs):
            self.msgs = msgs

        async def get_messages(self, ent, limit=40, **kw):
            return self.msgs

    def tgio(msgs, agent_ids):
        t = TelegramIO(Client(msgs), object(), object(), NS(id=1), {"agent_sent_ids": agent_ids})
        return asyncio.run(t.owner_active())

    assert tgio([m(5, True, "685", 3)], []) is True                    # owner typed 3 min ago
    assert tgio([m(5, True, "/games", 3)], [5]) is False               # that was the agent
    assert tgio([m(5, True, "/test_agent", 3)], []) is False           # owner asking the agent to test
    assert tgio([m(6, False, "bot reply", 1), m(5, True, "LOCK", 45)], []) is False  # older than 30 min


ANNOUNCE = "🆕 New question: Commit Count · 1 mark\nDeadline: 20 Dec, 11:59 pm IST\nTap Open to see it."


def test_new_question_announcement_format():
    v = S.classify(ANNOUNCE, at(16, 2))
    assert S.is_question(ANNOUNCE) and v.title == "Commit Count" and v.marks == "1"
    assert v.deadline == at(20, 23, 59) and not v.in_scope            # multi-day, even at night
    short = ANNOUNCE.replace("20 Dec, 11:59 pm", "16 Dec, 4:30 am")
    assert S.classify(short, at(16, 2)).in_scope                       # 2.5 h window
    assert S.classify(short.replace("4:30 am", "5:30 pm"), at(16, 14)).in_scope   # daytime, 3.5 h


def test_bare_open_button_only_on_own_announcement(tmp_path):
    sc = S.Scope(kind="question", key="commit-count", title="Commit Count", text=ANNOUNCE, start_msg_id=1200)
    g = guard(tmp_path, sc)
    assert g.check_click("Open", 1200) is None
    assert g.check_click("Open", 1199) is not None        # some other message's Open button
    assert g.check_click("LOCK", 1200) is not None
