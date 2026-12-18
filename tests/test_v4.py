"""v4 features: relay corrections, no repeat submissions, live self-test, re-solve on a wrong verdict."""
import asyncio
import time

from agent.handlers import Handlers, pick_fragments, blob_hash, parse_blob_task
from tests.test_handlers import FakeTG, RELAY_17, TEAMMATE_1, TEST_13, AWAKE_13, at
from tests.test_scope import AWAKE
from tests import test_dispatch as TD

RID = "relay-d7d8c9650f"
F1, F2, F3 = "3611BF250BEB", "EF5D43AB3792", "0A1B2C3D4E5F"


def go(c):
    return asyncio.run(c)


class ReplyTG(FakeTG):
    """Bot replies come from a queue (the last one repeats)."""

    def __init__(self, replies, **kw):
        super().__init__(**kw)
        self.replies = list(replies)

    async def wait_new(self, chat, after, timeout=20):
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


def bot_answers(tg):
    return [t for c, t in tg.sent if c == "bot"]


# ------------------------------------------------------------------ fragment picking

def cur():
    return {"my_n": 2, "mine": F2, "n": 3}


def test_latest_post_wins_and_my_number_is_never_overridden():
    c = [(10, "1", "AAAAAAAAAAAA", "group"), (20, "1", F1, "group"),          # typo, then the correction
         (30, "2", "FFFFFFFFFFFF", "group"),                                  # someone claims MY number
         (40, "3", F3, "group")]
    assert pick_fragments(cur(), c) == {"1": F1, "2": F2, "3": F3}


def test_wrong_length_is_ignored_when_a_right_length_value_exists():
    c = [(10, "3", F3, "group"), (20, "3", "0A1B2C3D4E", "group")]           # newer but 10 chars (cut off)
    assert pick_fragments(cur(), c)["3"] == F3
    assert pick_fragments(cur(), [(20, "3", "0A1B2C3D4E", "group")])["3"] == "0A1B2C3D4E"   # better than nothing


def test_explicit_fragment_post_beats_a_newer_pasted_trio_with_a_typo():
    c = [(10, "1", F1, "group", True), (20, "1", "3611BF250BEC", "group", False), (20, "3", F3, "group", False)]
    assert pick_fragments(cur(), c) == {"1": F1, "2": F2, "3": F3}


# ------------------------------------------------------------------ relay end to end

def test_relay_uses_a_teammates_correction(monkeypatch):
    now = at(17, 3, 10).timestamp()
    monkeypatch.setattr(time, "time", lambda: now)
    # newest first: the teammate corrected fragment 3 after a typo
    tg = FakeTG(group_msgs=[(False, f"sorry, fragment 3: {F3}"), (False, "fragment 3: 0A1B2C3D4E5E"),
                            (False, TEAMMATE_1)])
    h = Handlers({}, tg, lambda: None, "Altaf")
    go(h.try_handle(RELAY_17, at(17, 3, 10)))
    assert f"/answer {RID} {F1}-{F2}-{F3}" in bot_answers(tg)


def test_relay_ignores_old_relays_and_other_relay_ids(monkeypatch):
    now = at(17, 3, 10).timestamp()
    monkeypatch.setattr(time, "time", lambda: now)
    tg = FakeTG(group_msgs=[(False, TEAMMATE_1), (False, "relay-aaaaaaaaaa fragment 3: 111111111111")])
    h = Handlers({}, tg, lambda: None, "Altaf")
    go(h.try_handle(RELAY_17, at(17, 3, 10)))
    assert h.missing(RID) == [3] and not bot_answers(tg)

    # yesterday's fragment 3 (older than the relay window) must not be used either
    class OldTG(FakeTG):
        async def recent_full(self, chat, limit=80):
            out = await super().recent_full(chat, limit)
            for m in out:
                if m["text"].startswith("fragment 3"):
                    m["ts"] = now - 86400
            return out
    tg2 = OldTG(group_msgs=[(False, TEAMMATE_1), (False, "fragment 3: 111111111111")])
    h2 = Handlers({}, tg2, lambda: None, "Altaf")
    go(h2.try_handle(RELAY_17, at(17, 3, 10)))
    assert h2.missing(RID) == [3]


def test_rejected_trio_is_not_resent_but_a_corrected_one_is(monkeypatch):
    now = at(17, 3, 10).timestamp()
    monkeypatch.setattr(time, "time", lambda: now)
    tg = ReplyTG(["Incorrect. Those fragments don't match.", "Correct! Recorded for your group."],
                 group_msgs=[(False, "fragment 3: 999999999999"), (False, TEAMMATE_1)])
    state = {}
    h = Handlers(state, tg, lambda: None, "Altaf")
    go(h.try_handle(RELAY_17, at(17, 3, 10)))
    assert bot_answers(tg) == [f"/answer {RID} {F1}-{F2}-999999999999"]
    assert any("is wrong" in t for c, t in tg.sent if c == "group")
    # not resent while nothing changed (P2 limits answer changes)
    go(h.tick_all())
    go(h.tick_all())
    assert len(bot_answers(tg)) == 1
    # the teammate posts the right fragment: resubmitted once, accepted
    tg.group.insert(0, (False, f"oops, fragment 3 is {F3}"))
    go(h.tick_all())
    assert bot_answers(tg)[-1] == f"/answer {RID} {F1}-{F2}-{F3}" and len(bot_answers(tg)) == 2
    assert state["relays"][RID]["submitted"] and not h.relay_active()
    assert any("corrected" in n for n in tg.notes)


def test_closed_relay_is_never_retried(monkeypatch):
    now = at(17, 3, 10).timestamp()
    monkeypatch.setattr(time, "time", lambda: now)
    tg = ReplyTG(["Incorrect. Submissions are closed for this relay."],
                 group_msgs=[(False, f"fragment 3: {F3}"), (False, TEAMMATE_1)])
    h = Handlers({}, tg, lambda: None, "Altaf")
    go(h.try_handle(RELAY_17, at(17, 3, 10)))
    tg.group.insert(0, (False, "fragment 3: 888888888888"))
    go(h.tick_all())
    assert len(bot_answers(tg)) == 1


def test_dm_fragment_is_reposted_and_a_corrected_trio_is_dmd_again(monkeypatch):
    now = at(17, 3, 10).timestamp()
    monkeypatch.setattr(time, "time", lambda: now)

    class DMTG(ReplyTG):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.dm_entities = {"geekyayaz": object()}
            self.dm_names = {"geekyayaz": "Ayaz"}
            self.dm = [(False, f"my fragment 1 is {F1}", now - 60)]   # newest first
            self.dm_sent = []

        async def recent_dm(self, name, limit=30):
            return list(self.dm)

        async def send_dm(self, name, text):
            self.dm_sent.append(text)
            return 1

    tg = DMTG(["Incorrect.", "Correct!"], group_msgs=[(False, "fragment 3: 777777777777")])
    h = Handlers({}, tg, lambda: None, "Altaf")
    go(h.try_handle(RELAY_17, at(17, 3, 10)))
    reposts = [t for c, t in tg.sent if c == "group" and "Ayaz's fragment 1" in t]
    assert len(reposts) == 1
    assert tg.dm_sent == [f"{F1}-{F2}-777777777777"]
    go(h.tick_all())
    assert len([t for c, t in tg.sent if c == "group" and "Ayaz's fragment 1" in t]) == 1   # reposted once only
    tg.group.insert(0, (False, f"fragment 3: {F3}"))
    go(h.tick_all())
    assert tg.dm_sent == [f"{F1}-{F2}-777777777777", f"{F1}-{F2}-{F3}"]


# ------------------------------------------------------------------ git blob newline variant

def test_blob_retries_the_other_newline_variant_once_when_wrong():
    tg = ReplyTG(["Wrong hash. Try again.", "Correct. 0 marks; completed!"])
    h = Handlers({}, tg, lambda: None)
    go(h.try_handle(AWAKE_13, at(13, 2, 57)))
    line = "The moon has filed a bug report. 28BEFFBD9671"
    assert bot_answers(tg) == [f"/answer awake-995b75d7df {blob_hash(line)}",
                               f"/answer awake-995b75d7df {blob_hash(line + chr(10))}"]


def test_blob_never_retries_when_closed():
    tg = ReplyTG(["Wrong. Submissions are closed."])
    h = Handlers({}, tg, lambda: None)
    go(h.try_handle(AWAKE_13, at(13, 2, 57)))
    assert len(bot_answers(tg)) == 1


def test_explicit_trailing_newline_is_honoured():
    t = AWAKE_13.replace("(no trailing newline)", "(followed by a trailing newline)")
    assert parse_blob_task(t)["newline"] is True
    assert parse_blob_task(AWAKE_13)["newline"] is False


# ------------------------------------------------------------------ live self-test

def test_selftest_pass_and_timeout(monkeypatch):
    clock = [at(18, 23, 0).timestamp()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    tg = FakeTG(bot_reply="Correct. Your agent can receive a task and send a correct answer.")
    state = {}
    h = Handlers(state, tg, lambda: None)
    go(h.start_selftest())
    assert tg.sent == [("bot", "/test_agent")]
    go(h.try_handle(TEST_13, at(18, 23, 0)))       # the practice task, via the normal pipeline
    assert state["selftest"]["status"] == "pass" and any("PASSED" in n for n in tg.notes)
    # a second run where no task ever comes
    go(h.start_selftest())
    clock[0] += 400
    go(h.check_selftest())
    assert state["selftest"]["status"] == "fail" and any("FAILED" in n for n in tg.notes)
    assert any("Live test" in l for _, l in state["journal"])


# ------------------------------------------------------------------ dispatcher: wrong verdict

def test_wrong_verdict_gets_one_resolve_with_feedback():
    tg = TD.TG(latest=[(940, "Incorrect. The hash doesn't match."), (942, "Correct. 0 marks; completed!")])
    d, runs, state = TD.make(tg)
    go(d.handle_incoming([("bot", 938, AWAKE, at(15, 2, 55))]))
    assert len(runs) == 2 and "WRONG" in runs[1]["trigger"] and "DIFFERENT" in runs[1]["trigger"]
    assert state["handled"]["awake-b043e95f54"]["status"] == "done"


def test_second_wrong_verdict_stops_and_alerts():
    tg = TD.TG(latest=[(940, "Incorrect."), (942, "Incorrect again.")])
    d, runs, state = TD.make(tg)
    go(d.handle_incoming([("bot", 938, AWAKE, at(15, 2, 55))]))
    assert len(runs) == 2 and state["handled"]["awake-b043e95f54"]["status"] == "unconfirmed"
    assert any("wrong twice" in n for n in tg.notes)


def test_closed_verdict_is_not_retried():
    tg = TD.TG(latest=[(940, "Incorrect. This question is closed.")])
    d, runs, state = TD.make(tg)
    go(d.handle_incoming([("bot", 938, AWAKE, at(15, 2, 55))]))
    assert len(runs) == 1 and any("no longer takes answers" in n for n in tg.notes)


def test_same_message_from_event_and_sweep_is_dispatched_once():
    tg = TD.TG(latest=[(940, "Correct. completed!")])
    d, runs, _ = TD.make(tg)
    go(d.handle_incoming([("bot", 938, AWAKE, at(15, 2, 55)), ("bot", 938, AWAKE, at(15, 2, 55))]))
    assert len(runs) == 1


# ------------------------------------------------------------------ guard: never resend a rejected answer

def test_guard_blocks_resending_an_answer_the_bot_rejected(tmp_path):
    from agent import scope as S
    from agent.tools import Guard
    from tests.test_agent import make_cfg
    cfg = make_cfg(tmp_path)
    state = {}
    g = Guard(cfg, state, scope=S.Scope(kind="question", key="q1", text="/answer q1 VALUE", start_msg_id=1))
    assert g.check_scope_send("bot", "/answer q1 42", 1, "") is None
    g.record_rejected("/answer q1 42")
    assert g.check_scope_send("bot", "/answer@tdsiitmbot q1  42", 1, "").startswith("Blocked: the bot already")
    assert g.check_scope_send("bot", "/answer q1 43", 1, "") is None
