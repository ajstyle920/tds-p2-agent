"""Decides, in plain code, what to do with each bot message and each /games check.

In-scope question  -> run the brain on it (one question per run) and make sure its flow finishes.
Out-of-scope       -> one note in Saved Messages (title, marks, deadline); nothing sent, nothing pressed.
Owner active       -> stay quiet (the owner messaged the bot in the last 30 minutes).
"""
import hashlib
import logging
import re
import time
from datetime import datetime, timezone

from . import scope as S
from .handlers import CLOSED_REPLY, WRONG_REPLY, journal, parse_relay

log = logging.getLogger("dispatch")
FLOW_TTL = 2 * 3600
MAX_FLOW_ATTEMPTS = 3


def fmt_deadline(dt) -> str:
    return dt.strftime("%a %d %b, %I:%M %p IST") if dt else "not stated"


class Dispatcher:
    def __init__(self, state: dict, tg, run_fn, save_fn, fetch_games_fn, task_model: str, handlers=None,
                 owner: str = "the owner"):
        self.handlers = handlers          # agent.handlers.Handlers: known task types solved in code (no LLM)
        self.owner = owner
        self.state = state
        self.tg = tg
        self.run = run_fn                # async (trigger, model, scope=...) -> result dict | None
        self.save = save_fn
        self.fetch_games = fetch_games_fn  # async () -> (message id, text)
        self.task_model = task_model
        self._done_keys: list = []       # (chat, id, text hash) already dispatched: events + sweeps never double up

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
        journal(self.state, f"📌 Left for you: {v.title} (deadline {fmt_deadline(v.deadline)})")
        await self.tg.notify_owner(f"📌 New question for YOU (I'm not answering it): {v.title} · "
                                   f"{v.marks or '?'} mark(s) · deadline: {fmt_deadline(v.deadline)}.")

    def scope_for(self, v, text: str, msg_id: int, chat: str) -> S.Scope:
        practice = bool(S.AGENT_TEST.search(text))
        return S.Scope(kind="question", key="agent-test" if practice else v.key, title=v.title, text=text,
                       start_msg_id=msg_id, practice=practice,
                       allow_group=(chat == "group" or bool(re.search(r"\bgroup\b", text, re.I))))

    async def handle_in_scope(self, v, sc: S.Scope, opening_text: str):
        handled = self.state.setdefault("handled", {})
        h = handled.get(sc.key, {})
        if h.get("status") == "done":
            return
        if h.get("status") == "unconfirmed" and time.time() - h.get("t", 0) < 1800 and not sc.practice:
            log.info("'%s' was tried %.0f min ago and not confirmed (owner alerted); not re-running yet",
                     sc.key, (time.time() - h["t"]) / 60)
            return
        if await self.tg.owner_active():
            log.info("Owner active in bot chat; staying quiet on %s", sc.key)
            if self.throttled(f"quiet_notice:{sc.key}", 6 * 3600):
                await self.tg.notify_owner(f"'{v.title}' arrived while you were active in the bot chat, "
                                           "so I left it to you.")
            return
        if self.handlers is not None and await self.handlers.try_handle(sc.text, datetime.now(timezone.utc)):
            log.info("Handled '%s' in code (no LLM)", sc.title)
            return
        self.state["active_flow"] = {"key": sc.key, "title": sc.title, "text": sc.text[:4000],
                                     "start": sc.start_msg_id, "allow_group": sc.allow_group,
                                     "practice": sc.practice, "until": time.time() + FLOW_TTL}
        self.save()
        trigger = (f"IN-SCOPE QUESTION ({v.reason}): '{v.title}' · {v.marks or '?'} mark(s) · "
                   f"deadline {fmt_deadline(v.deadline)}.\n\n{opening_text}")
        wrong_retries = 0
        why = "the bot never confirmed it"
        for attempt in range(1, MAX_FLOW_ATTEMPTS + 1):
            result = await self.run(trigger, self.task_model, scope=sc)
            if result and result.get("owner_active"):
                return
            latest_id, latest_text = await self.tg.latest_incoming("bot")
            fresh = latest_id >= sc.start_msg_id
            st = S.flow_state(latest_text) if fresh else "unknown"
            log.info("Flow %s after attempt %d: %s", sc.key, attempt, st)
            if st == "done":
                handled[sc.key] = {"status": "done", "t": time.time()}
                self.state.pop("active_flow", None)
                journal(self.state, f"✅ {v.title}: answered (AI), bot confirmed")
                self.save()
                return
            if fresh and CLOSED_REPLY.search(latest_text):
                why = "the bot says it no longer takes answers"
                break   # closed / no attempts left: never retry
            if fresh and WRONG_REPLY.search(latest_text):
                if wrong_retries >= 1:
                    why = "the bot said the answer was wrong twice"
                    break
                wrong_retries += 1
                done = "\n".join((result or {}).get("actions", [])[-6:]) or "(none recorded)"
                log.info("Flow %s: bot said WRONG; one re-solve with its feedback", sc.key)
                trigger = (f"The bot says the answer you sent for '{v.title}' is WRONG. Its reply (#{latest_id}):\n"
                           f"{latest_text[:1500]}\n\nWhat you sent before:\n{done}\n\nRe-read the question "
                           f"below, use the bot's feedback, and solve it again from scratch with a different method. "
                           f"Send ONE corrected answer only if it is DIFFERENT from what you sent before; if you "
                           f"can't do better, stop without sending.\n\nQuestion:\n{opening_text[:3000]}")
                continue
            if st != "pending":
                break
            trigger = (f"The flow for '{v.title}' is NOT finished. The bot's latest message (#{latest_id}) is:\n"
                       f"{latest_text[:2000]}\n\nDo the next step only, then read the reply.")
        handled[sc.key] = {"status": "unconfirmed", "t": time.time()}
        journal(self.state, f"⚠️ {v.title}: not confirmed ({why})")
        self.save()
        _, latest_text = await self.tg.latest_incoming("bot")
        await self.tg.notify_owner(f"⚠️ I couldn't confirm that '{v.title}' was submitted ({why}). Latest bot "
                                   f"message:\n{latest_text[:600]}")
        await self.alert_group(v, sc)

    async def alert_group(self, v, sc):
        """Saved Messages don't wake anyone. For marked questions, also tell the P2 group (once per question)."""
        if sc.practice or (v.marks or "1") in ("0", "0.0"):
            return
        if not self.throttled(f"group_alert:{sc.key}", 12 * 3600):
            return
        try:
            await self.tg.send("group", f"⚠️ {self.owner}'s agent couldn't finish '{v.title}' "
                                        f"(deadline {fmt_deadline(v.deadline)}). {self.owner}, please check the bot.")
        except Exception as e:  # noqa: BLE001
            log.warning("group alert failed: %s", e)

    async def handle_incoming(self, batch):
        """batch: list of (chat, message id, text, datetime)."""
        for chat, mid, text, date in batch:
            if chat == "bot" and mid:
                self.state["last_bot_id"] = max(self.state.get("last_bot_id", 0), mid)   # for catch-up
            dk = (chat, mid, hashlib.sha1((text or "").encode()).hexdigest()[:10])
            if mid and dk in self._done_keys:
                continue  # the same message from both the live event and a catch-up sweep
            self._done_keys = (self._done_keys + [dk])[-500:]
            when = date or datetime.now(timezone.utc)
            relay = chat == "bot" and self.handlers is not None and parse_relay(text, when)
            if mid and mid <= self.tg.last_seen.get(chat, 0) and not (relay or S.is_question(text)):
                continue  # a flow message one of our own runs already read. New QUESTIONS are never skipped
                          # this way: they may have arrived while a run or a /games check was waiting for
                          # some other reply. Their own question keys stop double answers.
            if relay:
                # Group relays: always post my fragment and submit once all are in (no LLM, any hour).
                await self.handlers.try_handle(text, when)
                continue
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
        tries = self.state.setdefault("open_attempts", {})
        handled = self.state.setdefault("handled", {})
        found = 0
        for it in S.games_items(games):
            status = it["status"]
            if re.match(r"(Completed|Graded|Closed|Submissions are closed)", status, re.I):
                continue
            found += 1
            # Track each APPEARANCE of a question, not its title: "Agent, are you awake?" and "Agent Relay"
            # come back night after night under the same title, and an old "done" must not hide a new one.
            occ_base = f"{it['title']}|{hashlib.sha1(status.encode()).hexdigest()[:8]}"
            seen = first_seen.setdefault(occ_base, time.time())
            opened = datetime.fromtimestamp(seen, timezone.utc)
            text = f"{it['title']} · {it['marks']} mark\n{status}"
            v = S.classify(text, opened)
            occ = f"{v.key}:{hashlib.sha1(status.encode()).hexdigest()[:8]}:{datetime.now(S.IST):%Y-%m-%d}"
            relay_like = bool(re.search(r"relay", it["title"], re.I))
            if re.match(r"Attempted", status, re.I) and not (v.in_scope or relay_like):
                continue   # e.g. Participation Guess the owner already answered
            if handled.get(occ, {}).get("status") == "done":
                continue
            if (v.in_scope or relay_like) and tries.get(occ, 0) >= 3:
                continue   # tried 3 times today already; the owner and the group have been told
            if not (v.in_scope or relay_like):
                await self.notify_out_of_scope(v)
                continue
            # Open it in code and see whether a code handler knows this task type.
            tries[occ] = tries.get(occ, 0) + 1
            body = await self.open_item(mid, it["title"])
            if body and self.handlers is not None:
                when = datetime.now(timezone.utc)
                if parse_relay(body, when) or (not await self.tg.owner_active()):
                    if await self.handlers.try_handle(body, when):
                        log.info("Routine check: '%s' handled in code", it["title"])
                        continue
            if relay_like and not v.in_scope:
                continue
            # If the opened question carries its own id (/answer <id>), use it as the key, so the same question
            # arriving as a live message is recognised as already handled.
            idm = re.search(r"/answer(?:@\w+)?\s+([A-Za-z][\w-]*)\s", body or "")
            key = idm.group(1) if idm and idm.group(1).lower() not in ("hash", "value") else occ
            sc = S.Scope(kind="question", key=key, title=it["title"], text=(body or text), start_msg_id=mid)
            await self.handle_in_scope(v, sc, f"/games (message #{mid}) lists '{it['title']}' as: {status}. "
                                              f"I already pressed 'Open {it['title']}'; the bot showed:\n{(body or '')[:3000]}\n"
                                              "Read the question and complete it.")
            if key != occ and key in handled:
                handled[occ] = dict(handled[key])
        # forget appearances older than 3 days
        cutoff = time.time() - 3 * 86400
        for k in [k for k, t in first_seen.items() if t < cutoff]:
            first_seen.pop(k, None)
        self.save()
        log.info("Routine check: %d open item(s) on /games", found)

    async def open_item(self, games_msg_id: int, title: str) -> str:
        """Press 'Open <title>' on the /games message; return what the bot showed (question text)."""
        try:
            out = await self.tg.click("bot", games_msg_id, f"Open {title}")
        except Exception as e:  # noqa: BLE001
            log.warning("open_item %s failed: %s", title, e)
            return ""
        return out if isinstance(out, str) else ""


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
