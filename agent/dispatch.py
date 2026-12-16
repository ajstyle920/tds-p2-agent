"""Decides, in plain code, what to do with each bot message and each /games check.

In-scope question  -> run the brain on it (one question per run) and make sure its flow finishes.
Out-of-scope       -> one note in Saved Messages (title, marks, deadline); nothing sent, nothing pressed.
Owner active       -> stay quiet (the owner messaged the bot in the last 30 minutes).
"""
import logging
import re
import time
from datetime import datetime, timezone

from . import scope as S

log = logging.getLogger("dispatch")
FLOW_TTL = 2 * 3600
MAX_FLOW_ATTEMPTS = 3


def fmt_deadline(dt) -> str:
    return dt.strftime("%a %d %b, %I:%M %p IST") if dt else "not stated"


class Dispatcher:
    def __init__(self, state: dict, tg, run_fn, save_fn, fetch_games_fn, task_model: str):
        self.state = state
        self.tg = tg
        self.run = run_fn                # async (trigger, model, scope=...) -> result dict | None
        self.save = save_fn
        self.fetch_games = fetch_games_fn  # async () -> (message id, text)
        self.task_model = task_model

    def throttled(self, key: str, seconds: float) -> bool:
        if time.time() - self.state.get(key, 0) < seconds:
            return False
        self.state[key] = time.time()
        self.save()
        return True

    async def notify_out_of_scope(self, v):
        notified = self.state.setdefault("notified", {})
        if v.key in notified:
            return
        notified[v.key] = time.time()
        self.save()
        log.info("Out of scope, left for owner: %s (%s)", v.title, v.reason)
        await self.tg.notify_owner(f"📌 New question for YOU (I'm not answering it): {v.title} · "
                                   f"{v.marks or '?'} mark(s) · deadline: {fmt_deadline(v.deadline)}.")

    def scope_for(self, v, text: str, msg_id: int, chat: str) -> S.Scope:
        practice = bool(S.AGENT_TEST.search(text))
        return S.Scope(kind="question", key="agent-test" if practice else v.key, title=v.title, text=text,
                       start_msg_id=msg_id, practice=practice,
                       allow_group=(chat == "group" or bool(re.search(r"\bgroup\b", text, re.I))))

    async def handle_in_scope(self, v, sc: S.Scope, opening_text: str):
        handled = self.state.setdefault("handled", {})
        if handled.get(sc.key, {}).get("status") == "done":
            return
        if await self.tg.owner_active():
            log.info("Owner active in bot chat; staying quiet on %s", sc.key)
            if self.throttled(f"quiet_notice:{sc.key}", 6 * 3600):
                await self.tg.notify_owner(f"'{v.title}' arrived while you were active in the bot chat, "
                                           "so I left it to you.")
            return
        self.state["active_flow"] = {"key": sc.key, "title": sc.title, "text": sc.text[:4000],
                                     "start": sc.start_msg_id, "allow_group": sc.allow_group,
                                     "practice": sc.practice, "until": time.time() + FLOW_TTL}
        self.save()
        trigger = (f"IN-SCOPE QUESTION ({v.reason}): '{v.title}' · {v.marks or '?'} mark(s) · "
                   f"deadline {fmt_deadline(v.deadline)}.\n\n{opening_text}")
        for attempt in range(1, MAX_FLOW_ATTEMPTS + 1):
            result = await self.run(trigger, self.task_model, scope=sc)
            if result and result.get("owner_active"):
                return
            latest_id, latest_text = await self.tg.latest_incoming("bot")
            st = S.flow_state(latest_text) if latest_id >= sc.start_msg_id else "unknown"
            log.info("Flow %s after attempt %d: %s", sc.key, attempt, st)
            if st == "done":
                handled[sc.key] = {"status": "done", "t": time.time()}
                self.state.pop("active_flow", None)
                self.save()
                return
            if st != "pending":
                break
            trigger = (f"The flow for '{v.title}' is NOT finished. The bot's latest message (#{latest_id}) is:\n"
                       f"{latest_text[:2000]}\n\nDo the next step only, then read the reply.")
        handled[sc.key] = {"status": "unconfirmed", "t": time.time()}
        self.save()
        _, latest_text = await self.tg.latest_incoming("bot")
        await self.tg.notify_owner(f"⚠️ I couldn't confirm that '{v.title}' was submitted. Latest bot message:\n"
                                   f"{latest_text[:600]}")

    async def handle_incoming(self, batch):
        """batch: list of (chat, message id, text, datetime)."""
        for chat, mid, text, date in batch:
            if chat == "bot" and mid:
                self.state["last_bot_id"] = max(self.state.get("last_bot_id", 0), mid)   # for catch-up
            if mid and mid <= self.tg.last_seen.get(chat, 0):
                continue  # one of our own runs already read it
            when = date or datetime.now(timezone.utc)
            if S.is_question(text):
                v = S.classify(text, when)
                log.info("Question #%s '%s': %s (%s)", mid, v.title,
                         "IN scope" if v.in_scope else "out of scope", v.reason)
                if v.in_scope:
                    sc = self.scope_for(v, text, mid, chat)
                    if sc.practice:
                        self.state.setdefault("handled", {}).pop("agent-test", None)  # each practice task is new
                    await self.handle_in_scope(v, sc, f"[{chat} #{mid}] {text}")
                else:
                    await self.notify_out_of_scope(v)
                continue
            flow = self.state.get("active_flow")
            if (flow and time.time() < flow["until"] and mid >= flow["start"]
                    and self.state.get("handled", {}).get(flow["key"], {}).get("status") != "done"
                    and not S.PROTECTED_FLOW.search(text)):
                v = S.Verdict(True, "continuing an in-scope flow", flow["title"], "", None, flow["key"])
                sc = S.Scope(kind="question", key=flow["key"], title=flow["title"], text=flow["text"],
                             start_msg_id=flow["start"], allow_group=flow.get("allow_group", False),
                             practice=flow.get("practice", False), agent_acted=True)
                await self.handle_in_scope(v, sc, f"New message in the flow: [{chat} #{mid}] {text}")
            # anything else (replies to the owner's own actions, /games lists, chatter): ignore

    async def routine_check(self):
        self.state["last_games_check"] = time.time()
        self.save()
        if await self.tg.owner_active():
            log.info("Routine check skipped: owner active in the bot chat")
            return
        mid, games = await self.fetch_games()
        first_seen = self.state.setdefault("first_seen", {})
        found = 0
        for it in S.games_items(games):
            if not re.match(r"(Not attempted|Open\b|Available)", it["status"], re.I):
                continue
            found += 1
            seen = first_seen.setdefault(it["title"], time.time())
            opened = datetime.fromtimestamp(seen, timezone.utc)
            text = f"{it['title']} · {it['marks']} mark\n{it['status']}"
            v = S.classify(text, opened)
            if not v.in_scope:
                await self.notify_out_of_scope(v)
                continue
            sc = S.Scope(kind="question", key=v.key, title=it["title"], text=text, start_msg_id=mid)
            await self.handle_in_scope(v, sc, f"/games (message #{mid}) lists '{it['title']}' as: {it['status']}. "
                                              f"Press the button 'Open {it['title']}' on message #{mid}, read the "
                                              "question, and complete it.")
        self.save()
        log.info("Routine check: %d open item(s) on /games", found)


async def catch_up(tg, state, max_age_hours: float = 6) -> list:
    """Bot messages that arrived while the agent was down (Telegram doesn't redeliver them).
    Only messages newer than the last one we processed and younger than `max_age_hours`.
    First run ever: just remember the newest id, replay nothing."""
    from datetime import timedelta
    msgs = await tg.client.get_messages(tg.entity("bot"), limit=15)
    incoming = [m for m in msgs if m and not m.out]
    if not incoming:
        return []
    last = state.get("last_bot_id")
    if last is None:
        state["last_bot_id"] = max(m.id for m in incoming)
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    missed = [m for m in incoming if m.id > last and m.date.replace(tzinfo=timezone.utc) >= cutoff]
    return [("bot", m.id, m.message or "", m.date) for m in sorted(missed, key=lambda m: m.id)]
