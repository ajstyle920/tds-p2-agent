"""Dispatcher decisions replayed on the real 15-16 Dec message sequences."""
import asyncio

from agent.dispatch import Dispatcher
from tests.test_scope import AWAKE, GAMES, P3, P3_CHECK, P3_DONE, P3_LOCK, TEST, at


class TG:
    def __init__(self, latest=None, active=False):
        self.last_seen = {"bot": 0, "group": 0}
        self.notes = []
        self.active = active
        self.latest_seq = list(latest or [])

    async def owner_active(self, minutes=30):
        return self.active

    async def latest_incoming(self, chat="bot"):
        if len(self.latest_seq) > 1:
            return self.latest_seq.pop(0)
        return self.latest_seq[0] if self.latest_seq else (0, "")

    async def notify_owner(self, text):
        self.notes.append(text)


def make(tg, games=(900, GAMES)):
    runs, state = [], {}

    async def run(trigger, model, scope=None, **kw):
        runs.append({"trigger": trigger, "scope": scope, "model": model})
        return {"summary": "ok", "actions": [], "owner_active": False}

    async def fetch_games():
        return games
    return Dispatcher(state, tg, run, lambda: None, fetch_games, "gpt-5.4-mini"), runs, state


def go(c):
    return asyncio.run(c)


def test_p3_at_night_is_only_flagged_once():
    tg = TG()
    d, runs, _ = make(tg)
    go(d.handle_incoming([("bot", 961, P3, at(16, 6, 11))]))
    go(d.handle_incoming([("bot", 974, P3, at(16, 12, 8))]))
    assert runs == []
    assert len(tg.notes) == 1 and "Participation Guess 3" in tg.notes[0] and "1 mark" in tg.notes[0]


def test_owner_driven_p3_flow_messages_are_ignored():
    tg = TG()
    d, runs, _ = make(tg)
    go(d.handle_incoming([("bot", 983, P3_CHECK, at(16, 12, 17)), ("bot", 988, P3_LOCK, at(16, 12, 17)),
                          ("bot", 993, P3_DONE, at(16, 12, 17)), ("bot", 994, GAMES, at(16, 12, 18))]))
    assert runs == [] and tg.notes == []


def test_awake_question_runs_once_and_completes():
    tg = TG(latest=[(940, "Correct. Your human can keep sleeping. 0 marks; completed!")])
    d, runs, state = make(tg)
    go(d.handle_incoming([("bot", 938, AWAKE, at(15, 2, 55))]))
    assert len(runs) == 1
    sc = runs[0]["scope"]
    assert sc.key == "awake-b043e95f54" and sc.start_msg_id == 938 and "IN-SCOPE" in runs[0]["trigger"]
    assert state["handled"]["awake-b043e95f54"]["status"] == "done" and "active_flow" not in state
    go(d.handle_incoming([("bot", 941, AWAKE, at(15, 3, 0))]))   # duplicate notification
    assert len(runs) == 1


def test_owner_active_means_quiet():
    tg = TG(active=True)
    d, runs, _ = make(tg)
    go(d.handle_incoming([("bot", 938, AWAKE, at(15, 2, 55))]))
    assert runs == [] and len(tg.notes) == 1 and "left it to you" in tg.notes[0]
    go(d.routine_check())
    assert runs == []


def test_unfinished_flow_is_continued_until_confirmed():
    tg = TG(latest=[(941, "Not submitted yet. Answer: 42. Reply YES or NO."), (943, "✅ Answer recorded.")])
    d, runs, state = make(tg)
    go(d.handle_incoming([("bot", 938, AWAKE, at(15, 2, 55))]))
    assert len(runs) == 2 and "NOT finished" in runs[1]["trigger"]
    assert state["handled"]["awake-b043e95f54"]["status"] == "done"


def test_never_confirmed_flow_warns_owner():
    tg = TG(latest=[(941, "Not submitted yet. Reply YES or NO.")])
    d, runs, state = make(tg)
    go(d.handle_incoming([("bot", 938, AWAKE, at(15, 2, 55))]))
    assert len(runs) == 3 and state["handled"]["awake-b043e95f54"]["status"] == "unconfirmed"
    assert any("couldn't confirm" in n for n in tg.notes)


def test_flow_messages_continue_only_our_own_flow():
    tg = TG(latest=[(941, "Not submitted yet. Reply YES or NO.")] * 0 + [(960, "✅ done, recorded")])
    d, runs, state = make(tg)
    state["active_flow"] = {"key": "night-shift", "title": "Night Shift", "text": "Night Shift (1 mark)",
                            "start": 950, "until": 9e12}
    go(d.handle_incoming([("bot", 955, "Not submitted yet. Your answer: 42. Reply YES or NO.", at(16, 2))]))
    assert len(runs) == 1 and runs[0]["scope"].agent_acted
    go(d.handle_incoming([("bot", 956, P3_CHECK, at(16, 2))]))   # a prediction-flow message: never
    assert len(runs) == 1


def test_routine_check_runs_short_question_and_flags_p3(monkeypatch):
    import time as _t
    tg = TG(latest=[(901, "Correct. completed")])
    d, runs, state = make(tg)
    monkeypatch.setattr("agent.dispatch.time.time", lambda: at(16, 14).timestamp())
    go(d.routine_check())
    titles = [r["scope"].title for r in runs]
    assert titles == ["Night Shift"] and runs[0]["scope"].start_msg_id == 900
    assert "Open Night Shift" in runs[0]["trigger"]
    assert len(tg.notes) == 1 and "Participation Guess 3" in tg.notes[0]


def test_every_practice_task_runs():
    tg = TG(latest=[(11, "Correct. Your agent can receive a task and send a correct answer.")])
    d, runs, state = make(tg)
    go(d.handle_incoming([("bot", 10, TEST, at(16, 12, 30))]))
    go(d.handle_incoming([("bot", 12, TEST, at(16, 12, 40))]))
    assert len(runs) == 2 and all(r["scope"].practice and r["scope"].key == "agent-test" for r in runs)


def test_flow_messages_our_run_already_read_are_skipped_but_questions_are_not():
    import time as _t
    tg = TG(latest=[(941, "Correct. completed!")])
    tg.last_seen["bot"] = 940
    d, runs, state = make(tg)
    # an ordinary flow message a run already read: ignored
    go(d.handle_incoming([("bot", 939, "Thanks, noted.", at(15, 2, 55))]))
    assert runs == []
    # a NEW question that a /games check happened to read while waiting: still answered
    go(d.handle_incoming([("bot", 938, AWAKE, at(15, 2, 55))]))
    assert len(runs) == 1
    # the bot echoing the same question again (e.g. after /open): already done, not re-run
    go(d.handle_incoming([("bot", 942, AWAKE, at(15, 2, 56))]))
    assert len(runs) == 1
    # a question that was tried minutes ago and not confirmed (owner alerted) isn't re-run at once
    state["handled"]["awake-b043e95f54"] = {"status": "unconfirmed", "t": _t.time()}
    go(d.handle_incoming([("bot", 943, AWAKE, at(15, 2, 57))]))
    assert len(runs) == 1


def test_catch_up_replays_only_new_recent_bot_messages():
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace as NS
    from agent.dispatch import catch_up
    now = datetime.now(timezone.utc)

    def m(i, mins, out=False):
        return NS(id=i, out=out, message=f"msg {i}", date=now - timedelta(minutes=mins))

    class Client:
        async def get_messages(self, ent, limit=15):
            return [m(105, 1), m(104, 2, out=True), m(103, 5), m(102, 60 * 8), m(101, 10)]

    tg = NS(client=Client(), entity=lambda c: object())
    state = {}
    assert asyncio.run(catch_up(tg, state)) == [] and state["last_bot_id"] == 105   # first run: remember only
    state["last_bot_id"] = 101
    got = asyncio.run(catch_up(tg, state))
    assert [g[1] for g in got] == [103, 105]           # newer than 101, not ours, not older than 6 h


def test_a_question_that_comes_back_under_the_same_title_is_not_skipped(monkeypatch):
    """18 Dec: state held 'agent-relay'/'agent-are-you-awake' as done (by title) and 3 tries per title
    forever, so the next Relay or awake check listed in /games would have been skipped."""
    games = GAMES.replace("Agent, are you awake? · 0 marks\nCompleted · 0 marks",
                          "Agent, are you awake? · 0 marks\nNot attempted · Deadline: 19 Dec, 05:56 am IST")
    tg = TG(latest=[(901, "Correct. completed")])
    d, runs, state = make(tg, games=(900, games))
    state["handled"] = {"agent-are-you-awake": {"status": "done", "t": 0}, "agent-relay": {"status": "done", "t": 0}}
    state["open_attempts"] = {"agent-are-you-awake": 3, "agent-relay": 3}
    monkeypatch.setattr("agent.dispatch.time.time", lambda: at(19, 3).timestamp())
    go(d.routine_check())
    assert "Agent, are you awake?" in [r["scope"].title for r in runs]
