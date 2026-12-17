"""Known P2 task types, solved in plain code: no LLM, so they work even when the AI budget is gone.

- "Agent, are you awake?"  write an exact line, git blob hash, /answer <id> <hash>
- "Agent test" (/test_agent) same, but /test_agent <hash>
- "Agent Relay"            post my fragment in the P2 group, collect the others', submit 1st-2nd-3rd

Each handler returns True when it took the task (even if it then failed and alerted), False if the
text isn't its kind (the dispatcher then falls back to the LLM).
"""
import hashlib
import logging
import re
import time
from datetime import datetime

from . import scope as S

log = logging.getLogger("handlers")

OK_REPLY = re.compile(r"\bCorrect\b|\brecorded\b|\bcompleted\b|✅|\baccepted\b|already (?:answered|completed|submitted)",
                      re.I)
BAD_REPLY = re.compile(r"\bWrong\b|\bIncorrect\b|not correct|isn't correct|try again|must be|Open a question", re.I)

# ---------------------------------------------------------------- git blob tasks (awake / test_agent)

EXACT_LINE = re.compile(
    r"(?:following line|exact line|this line|exactly this)[^\n:]*:[ \t]*\n+[ \t]*(?P<line>[^\n]*\S)[ \t]*(?:\n|$)",
    re.I)
AWAKE_CMD = re.compile(r"/answer(?:@\w+)?\s+(?P<id>[A-Za-z][\w-]*)\s+HASH\b")
TEST_CMD = re.compile(r"/test_agent(?:@\w+)?\s+HASH\b")


def blob_hash(content: str) -> str:
    """Exactly what `git hash-object` prints for a file with this content (no trailing newline)."""
    data = content.encode()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def parse_blob_task(text: str):
    """-> dict(kind='awake'|'test', line=..., qid=...) or None."""
    if "hash" not in text.lower():
        return None
    m = EXACT_LINE.search(text)
    if not m:
        return None
    line = m.group("line").strip()
    if TEST_CMD.search(text) or S.AGENT_TEST.search(text):
        return {"kind": "test", "line": line, "qid": "agent-test"}
    a = AWAKE_CMD.search(text)
    if a:
        return {"kind": "awake", "line": line, "qid": a.group("id")}
    return None


# ---------------------------------------------------------------- Agent Relay

RELAY_ID = re.compile(r"\b(relay-[0-9a-f]{6,})\b", re.I)
MY_FRAGMENT = re.compile(r"Your fragment\s*(\d+)\s*[:=]\s*([0-9A-Za-z]{6,40})", re.I)
# Teammates write e.g. "My fragment 1 is 3611BF250BEB", "Fragment 2: EF5D43AB3792", "frag #3 = ABC..."
ANY_FRAGMENT = re.compile(r"\bfrag(?:ment)?\s*#?\s*(\d)\s*(?:is|:|=|-|–)?\s*\(?([0-9A-F]{8,40})\b", re.I)
TRIO = re.compile(r"\b([0-9A-F]{8,40})-([0-9A-F]{8,40})-([0-9A-F]{8,40})\b")
WORDS = {"two": 2, "three": 3, "four": 4, "five": 5}


def parse_relay(text: str, now: datetime):
    rid = RELAY_ID.search(text)
    mine = MY_FRAGMENT.search(text)
    if not (rid and mine):
        return None
    m = re.search(r"all\s+(two|three|four|five|\d)\s+(?:fragments|members)", text, re.I)
    n = 3
    if m:
        n = int(m.group(1)) if m.group(1).isdigit() else WORDS[m.group(1).lower()]
    dl = S.parse_deadline(text, now)
    return {"id": rid.group(1).lower(), "n": n, "my_n": int(mine.group(1)), "mine": mine.group(2).upper(),
            "deadline": dl.timestamp() if dl else time.time() + 3 * 3600,
            "frags": {str(int(mine.group(1))): mine.group(2).upper()},
            "posted": False, "submitted": False, "reminders": 0, "t": time.time()}


def fragments_in(text: str, n: int) -> dict:
    found = {}
    t = TRIO.search(text or "")
    if t and n == 3:
        found.update({"1": t.group(1).upper(), "2": t.group(2).upper(), "3": t.group(3).upper()})
    for m in ANY_FRAGMENT.finditer(text or ""):
        k = int(m.group(1))
        if 1 <= k <= n:
            found.setdefault(str(k), m.group(2).upper())
    return found


class Handlers:
    """tg: TelegramIO-like (send, wait_new, latest_id, recent, notify_owner, group_available)."""

    def __init__(self, state: dict, tg, save_fn, owner: str = "Altaf"):
        self.state = state
        self.tg = tg
        self.save = save_fn
        self.owner = owner

    # -- shared
    async def _send_bot(self, text: str) -> str:
        before = await self.tg.latest_id("bot")
        sent = await self.tg.send("bot", text)
        return await self.tg.wait_new("bot", max(before, sent), timeout=25)

    async def _group(self, text: str) -> bool:
        try:
            await self.tg.send("group", text)
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("group send failed: %s", e)
            return False

    # -- entry point
    async def try_handle(self, text: str, when: datetime, chat: str = "bot") -> bool:
        if chat != "bot":
            return False
        r = parse_relay(text, when)
        if r:
            await self.start_relay(r)
            return True
        b = parse_blob_task(text)
        if b:
            await self.blob(b)
            return True
        return False

    # -- awake / test
    async def blob(self, b: dict):
        handled = self.state.setdefault("handled", {})
        if b["kind"] == "awake" and handled.get(b["qid"], {}).get("status") == "done":
            return
        h = blob_hash(b["line"])
        cmd = f"/test_agent {h}" if b["kind"] == "test" else f"/answer {b['qid']} {h}"
        log.info("Code handler %s: line=%r -> %s", b["kind"], b["line"], h)
        reply = await self._send_bot(cmd)
        ok = bool(OK_REPLY.search(reply)) and not BAD_REPLY.search(reply)
        handled[b["qid"]] = {"status": "done" if ok else "unconfirmed", "t": time.time()}
        self.save()
        if ok:
            await self.tg.notify_owner(f"✅ {'Practice test' if b['kind'] == 'test' else b['qid']}: sent {cmd} "
                                       f"(code, no LLM). Bot: {reply[:200]}")
        else:
            await self.tg.notify_owner(f"⚠️ Sent {cmd} for '{b['qid']}' but the bot didn't confirm:\n{reply[:500]}")

    # -- relay
    async def start_relay(self, r: dict):
        relays = self.state.setdefault("relays", {})
        cur = relays.get(r["id"])
        if cur is None:
            relays[r["id"]] = cur = r
            log.info("Relay %s: I hold fragment %s/%s", r["id"], r["my_n"], r["n"])
        else:
            cur["frags"].update(r["frags"])
        self.save()
        await self.relay_tick(r["id"], first=True)

    async def scan_group(self, rid: str):
        cur = self.state["relays"][rid]
        try:
            msgs = await self.tg.recent("group", 80)
        except Exception as e:  # noqa: BLE001
            log.warning("relay scan failed: %s", e)
            return
        for sender_is_me, text in msgs:
            for k, v in fragments_in(text, cur["n"]).items():
                if k not in cur["frags"]:
                    log.info("Relay %s: got fragment %s from the group", rid, k)
                cur["frags"].setdefault(k, v)
            if sender_is_me and cur["mine"] in (text or "").upper():
                cur["posted"] = True

    async def scan_dms(self, rid: str):
        """Teammates who can't post in the group (e.g. Ayaz's secretary bot) send their fragment to the owner
        privately. Take fragments from those chats only, and repost each one in the group once."""
        cur = self.state["relays"][rid]
        names = list(getattr(self.tg, "dm_entities", {}) or {})
        for name in names:
            try:
                msgs = await self.tg.recent_dm(name, 30)
            except Exception as e:  # noqa: BLE001
                log.warning("relay DM scan (%s) failed: %s", name, e)
                continue
            who = (getattr(self.tg, "dm_names", {}) or {}).get(name) or name
            for is_me, text, ts in msgs:
                if is_me or ts < cur.get("t", 0) - 3 * 3600:
                    continue   # my own messages, or older than this relay
                other = RELAY_ID.search(text or "")
                if other and other.group(1).lower() != rid:
                    continue   # a fragment for a different relay
                for k, v in fragments_in(text, cur["n"]).items():
                    if k == str(cur["my_n"]):
                        continue   # never let a private message override my own fragment
                    if k not in cur["frags"]:
                        cur["frags"][k] = v
                        log.info("Relay %s: got fragment %s from %s privately", rid, k, who)
                    tag = f"{k}:{v}"
                    relayed = cur.setdefault("relayed", [])
                    if tag not in relayed and cur["frags"].get(k) == v:
                        if await self._group(f"🤖 {who}'s fragment {k}: {v} (sent to {self.owner} privately, "
                                             f"Agent Relay {rid})"):
                            relayed.append(tag)

    def missing(self, rid: str) -> list[int]:
        cur = self.state["relays"][rid]
        return [i for i in range(1, cur["n"] + 1) if str(i) not in cur["frags"]]

    async def relay_tick(self, rid: str, first: bool = False):
        cur = self.state["relays"].get(rid)
        if not cur or cur.get("submitted") or time.time() > cur["deadline"] + 60:
            return
        await self.scan_group(rid)
        await self.scan_dms(rid)
        dl = datetime.fromtimestamp(cur["deadline"], S.IST).strftime("%I:%M %p")
        if not cur["posted"]:
            if await self._group(f"🤖 {self.owner}'s agent — Agent Relay {cur['id']}: my fragment {cur['my_n']} is "
                                 f"{cur['mine']}. Post yours here as 'fragment N: XXXX'. Deadline {dl}."):
                cur["posted"] = True
                await self.tg.notify_owner(f"Relay {rid}: posted my fragment {cur['my_n']} in the group.")
        miss = self.missing(rid)
        if not miss:
            await self.submit_relay(rid)
        else:
            left = cur["deadline"] - time.time()
            due = [5400, 1800, 600]   # reminders 90, 30 and 10 minutes before the deadline
            if cur["reminders"] < len(due) and left < due[cur["reminders"]] and not first:
                cur["reminders"] += 1
                await self._group(f"⏰ Agent Relay {cur['id']}: still missing fragment "
                                  f"{', '.join(map(str, miss))}. Please post it here (deadline {dl}).")
        self.save()

    async def submit_relay(self, rid: str):
        cur = self.state["relays"][rid]
        trio = "-".join(cur["frags"][str(i)] for i in range(1, cur["n"] + 1))
        # Teammates whose agent works over DM (Ayaz) get the full answer first, exactly "1st-2nd-3rd".
        for name in list(getattr(self.tg, "dm_entities", {}) or {}):
            sent = cur.setdefault("dm_answer_sent", [])
            if name not in sent:
                try:
                    await self.tg.send_dm(name, trio)
                    sent.append(name)
                    log.info("Relay %s: sent the full answer to @%s privately", rid, name)
                except Exception as e:  # noqa: BLE001
                    log.warning("Relay %s: couldn't DM the answer to @%s: %s", rid, name, e)
        self.save()
        reply = await self._send_bot(f"/answer {rid} {trio}")
        ok = bool(OK_REPLY.search(reply)) and not BAD_REPLY.search(reply)
        if not ok:   # the bot also accepts it in the group
            log.info("Relay %s: private answer not confirmed (%s); trying the group", rid, reply[:200])
            before = await self.tg.latest_id("group")
            await self.tg.send("group", f"/answer@tdsiitmbot {rid} {trio}")
            g = await self.tg.wait_new("group", before, timeout=20)
            ok = bool(OK_REPLY.search(g)) and not BAD_REPLY.search(g)
            reply = reply + "\n[group] " + g
        cur["submitted"] = ok
        cur["last_reply"] = reply[-600:]
        self.state.setdefault("handled", {})[rid] = {"status": "done" if ok else "unconfirmed", "t": time.time()}
        self.save()
        if ok:
            await self._group(f"✅ Submitted Agent Relay {rid}: {trio}. Everyone send exactly this: "
                              f"/answer@tdsiitmbot {rid} {trio}")
            await self.tg.notify_owner(f"✅ Agent Relay {rid} submitted: {trio}\nBot: {reply[:300]}")
        else:
            await self.tg.notify_owner(f"⚠️ Agent Relay {rid}: submitted {trio} but the bot didn't confirm:\n{reply[:600]}")
            await self._group(f"⚠️ {self.owner}'s agent sent {trio} for {rid} but the bot didn't confirm. "
                              f"{self.owner}, please check.")

    async def tick_all(self):
        for rid, cur in list(self.state.get("relays", {}).items()):
            if not cur.get("submitted") and time.time() <= cur["deadline"] + 60:
                await self.relay_tick(rid)
            elif time.time() > cur["deadline"] + 7 * 86400:
                self.state["relays"].pop(rid, None)

    def relay_active(self) -> bool:
        return any(not c.get("submitted") and time.time() <= c["deadline"] + 60
                   for c in self.state.get("relays", {}).values())
