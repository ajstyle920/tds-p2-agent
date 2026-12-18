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
WRONG_REPLY = re.compile(r"\bWrong\b|\bIncorrect\b|not correct|isn't correct", re.I)
# The bot won't take another answer: never retry after these.
CLOSED_REPLY = re.compile(r"closed|no (?:more )?(?:attempts|changes|submissions)|limit (?:reached|exceeded)|"
                          r"deadline (?:has )?passed|too late|expired|already used", re.I)


def clean(reply: str) -> str:
    """The bot's words without TelegramIO's '#123 [18 Dec 23:00 IST] @tdsiitmbot:' headers."""
    lines = [l for l in (reply or "").splitlines() if not re.match(r"#\d+ \[", l.strip())]
    return " ".join(l.strip() for l in lines if l.strip())


def journal(state: dict, line: str) -> None:
    """One line per thing the agent did (or failed to do); the 8 AM summary is built from these."""
    j = state.setdefault("journal", [])
    j.append([time.time(), line[:300]])
    del j[:-200]


# ---------------------------------------------------------------- git blob tasks (awake / test_agent)

EXACT_LINE = re.compile(
    r"(?:following line|exact line|this line|exactly this)[^\n:]*:[ \t]*\n+[ \t]*(?P<line>[^\n]*\S)[ \t]*(?:\n|$)",
    re.I)
AWAKE_CMD = re.compile(r"/answer(?:@\w+)?\s+(?P<id>[A-Za-z][\w-]*)\s+HASH\b")
TEST_CMD = re.compile(r"/test_agent(?:@\w+)?\s+HASH\b")
# Every task so far said "no trailing newline" / "without a newline". If one ever asks for the newline, add it.
WANTS_NEWLINE = re.compile(r"(?:with|followed by|ending (?:in|with)|plus) (?:a |one )?(?:trailing )?newline", re.I)
NO_NEWLINE = re.compile(r"no (?:trailing )?newline|without (?:a |any )?(?:trailing )?newline", re.I)


def blob_hash(content: str) -> str:
    """Exactly what `git hash-object` prints for a file with this content (no trailing newline)."""
    data = content.encode()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def parse_blob_task(text: str):
    """-> dict(kind='awake'|'test', line=..., qid=..., newline=bool) or None."""
    if "hash" not in text.lower():
        return None
    m = EXACT_LINE.search(text)
    if not m:
        return None
    line = m.group("line").strip()
    nl = bool(WANTS_NEWLINE.search(text)) and not NO_NEWLINE.search(text)
    if TEST_CMD.search(text) or S.AGENT_TEST.search(text):
        return {"kind": "test", "line": line, "qid": "agent-test", "newline": nl}
    a = AWAKE_CMD.search(text)
    if a:
        return {"kind": "awake", "line": line, "qid": a.group("id"), "newline": nl}
    return None


# ---------------------------------------------------------------- Agent Relay

RELAY_ID = re.compile(r"\b(relay-[0-9a-f]{6,})\b", re.I)
MY_FRAGMENT = re.compile(r"Your fragment\s*(\d+)\s*[:=]\s*([0-9A-Za-z]{6,40})", re.I)
# Teammates write e.g. "My fragment 1 is 3611BF250BEB", "Fragment 2: EF5D43AB3792", "frag #3 = ABC..."
ANY_FRAGMENT = re.compile(r"\bfrag(?:ment)?\s*#?\s*(\d)\s*(?:is|:|=|-|–)?\s*\(?([0-9A-F]{8,40})\b", re.I)
TRIO = re.compile(r"\b([0-9A-F]{8,40})-([0-9A-F]{8,40})-([0-9A-F]{8,40})\b")
WORDS = {"two": 2, "three": 3, "four": 4, "five": 5}
RELAY_WINDOW = 3 * 3600        # fragments older than this before the relay arrived belong to an older relay
MAX_RELAY_SENDS = 3            # distinct trios the agent may submit for one relay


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


def fragment_posts(text: str, n: int) -> list:
    """[(k, value, explicit)]: explicit = 'fragment k: X'; not explicit = position k in a pasted 'A-B-C'."""
    found = {}
    t = TRIO.search(text or "")
    if t and n == 3:
        found.update({"1": (t.group(1).upper(), False), "2": (t.group(2).upper(), False),
                      "3": (t.group(3).upper(), False)})
    for m in ANY_FRAGMENT.finditer(text or ""):
        k = int(m.group(1))
        if 1 <= k <= n:
            found[str(k)] = (m.group(2).upper(), True)   # an explicit "fragment k: X" beats a trio in the same post
    return [(k, v, e) for k, (v, e) in found.items()]


def fragments_in(text: str, n: int) -> dict:
    return {k: v for k, v, _ in fragment_posts(text, n)}


def pick_fragments(cur: dict, candidates: list) -> dict:
    """candidates: (ts, k, value, source[, explicit]). Teammates fix typos by posting again (or editing), so
    for each fragment number the LATEST post wins. An explicit 'fragment k: X' beats a value taken from a
    pasted 'A-B-C' trio. Values whose length differs from my own fragment are typos/other text and only
    used if nothing of the right length exists. My own number always keeps my own fragment."""
    mine_k, width = str(cur["my_n"]), len(cur["mine"])
    by_k: dict = {}
    for c in candidates:
        ts, k, v = c[0], c[1], c[2]
        explicit = c[4] if len(c) > 4 else True
        if k != mine_k and 1 <= int(k) <= cur["n"]:
            by_k.setdefault(k, []).append((ts, v, explicit))
    out = {mine_k: cur["mine"]}
    for k, vals in by_k.items():
        pool = [c for c in vals if len(c[1]) == width] or vals
        pool = [c for c in pool if c[2]] or pool
        out[k] = max(pool, key=lambda c: c[0])[1]
    return out


class Handlers:
    """tg: TelegramIO-like (send, wait_new, latest_id, recent_full, notify_owner, dm_entities, recent_dm, send_dm)."""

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
        content = b["line"] + ("\n" if b.get("newline") else "")
        h = blob_hash(content)
        cmd = f"/test_agent {h}" if b["kind"] == "test" else f"/answer {b['qid']} {h}"
        log.info("Code handler %s: line=%r newline=%s -> %s", b["kind"], b["line"], b.get("newline"), h)
        reply = await self._send_bot(cmd)
        ok = bool(OK_REPLY.search(reply)) and not BAD_REPLY.search(reply)
        if not ok and WRONG_REPLY.search(reply) and not CLOSED_REPLY.search(reply):
            # The only judgment call in this task is the trailing newline: try the other variant once.
            alt = b["line"] if content.endswith("\n") else b["line"] + "\n"
            h2 = blob_hash(alt)
            cmd = f"/test_agent {h2}" if b["kind"] == "test" else f"/answer {b['qid']} {h2}"
            log.info("Code handler %s: bot said wrong; retrying once with the other newline variant", b["kind"])
            reply = await self._send_bot(cmd)
            ok = bool(OK_REPLY.search(reply)) and not BAD_REPLY.search(reply)
        handled[b["qid"]] = {"status": "done" if ok else "unconfirmed", "t": time.time()}
        label = "Practice test (/test_agent)" if b["kind"] == "test" else b["qid"]
        journal(self.state, f"{'✅' if ok else '⚠️'} {label}: {'accepted' if ok else 'NOT confirmed'} (code, no LLM)")
        st = self.state.get("selftest") or {}
        is_selftest = b["kind"] == "test" and st.get("status") == "waiting"
        if is_selftest:
            st.update(status="pass" if ok else "fail", done=time.time(), reply=reply[:300])
        self.save()
        if is_selftest:
            if ok:
                await self.tg.notify_owner(f"🧪✅ Live test PASSED: the bot sent a practice task, I solved it in code "
                                           f"and the bot said: {clean(reply)[:200]}")
            else:
                await self.tg.notify_owner(f"🧪❌ Live test FAILED: I sent {cmd} but the bot said: {clean(reply)[:500]}")
            return
        if ok:
            await self.tg.notify_owner(f"✅ {label}: sent {cmd} (code, no LLM). Bot: {clean(reply)[:200]}")
        else:
            await self.tg.notify_owner(f"⚠️ Sent {cmd} for '{b['qid']}' but the bot didn't confirm:\n{reply[:500]}")

    # -- relay
    async def start_relay(self, r: dict):
        relays = self.state.setdefault("relays", {})
        cur = relays.get(r["id"])
        if cur is None:
            relays[r["id"]] = cur = r
            log.info("Relay %s: I hold fragment %s/%s", r["id"], r["my_n"], r["n"])
            journal(self.state, f"👥 Agent Relay {r['id']}: got my fragment {r['my_n']}")
        self.save()
        await self.relay_tick(r["id"], first=True)

    async def _group_candidates(self, rid: str) -> list:
        cur = self.state["relays"][rid]
        try:
            msgs = await self.tg.recent_full("group", 100)
        except Exception as e:  # noqa: BLE001
            log.warning("relay scan failed: %s", e)
            return []
        out = []
        for m in msgs:
            text = m["text"] or ""
            if m["me"] and cur["mine"] in text.upper():
                cur["posted"] = True
            if m["agent"]:
                continue        # my agent's own posts (incl. reposts of DM fragments, which come from the DMs)
            if m["ts"] < cur.get("t", 0) - RELAY_WINDOW:
                continue        # fragments from an older relay
            other = RELAY_ID.search(text)
            if other and other.group(1).lower() != rid:
                continue        # a post about a different relay
            for k, v, explicit in fragment_posts(text, cur["n"]):
                out.append((m["ts"], k, v, "group", explicit))
        return out

    async def _dm_candidates(self, rid: str) -> list:
        """Teammates who can't post in the group (Ayaz's agent) send their fragment to the owner privately."""
        cur = self.state["relays"][rid]
        out = []
        for name in list(getattr(self.tg, "dm_entities", {}) or {}):
            try:
                msgs = await self.tg.recent_dm(name, 30)
            except Exception as e:  # noqa: BLE001
                log.warning("relay DM scan (%s) failed: %s", name, e)
                continue
            for is_me, text, ts in msgs:
                if is_me or ts < cur.get("t", 0) - RELAY_WINDOW:
                    continue   # my own messages, or older than this relay
                other = RELAY_ID.search(text or "")
                if other and other.group(1).lower() != rid:
                    continue   # a fragment for a different relay
                for k, v, explicit in fragment_posts(text, cur["n"]):
                    out.append((ts, k, v, "dm:" + name, explicit))
        return out

    async def collect(self, rid: str):
        """Re-read the group and the DMs and rebuild the fragment set (latest post per number wins)."""
        cur = self.state["relays"][rid]
        cands = await self._group_candidates(rid) + await self._dm_candidates(rid)
        new = pick_fragments(cur, cands)
        for k, v in new.items():
            old = cur["frags"].get(k)
            if old is None:
                log.info("Relay %s: got fragment %s", rid, k)
            elif old != v:
                log.info("Relay %s: fragment %s corrected %s -> %s", rid, k, old, v)
                await self.tg.notify_owner(f"👥 Relay {rid}: fragment {k} was corrected by a teammate: {old} → {v}. "
                                           "Using the newer one.")
        cur["frags"] = new
        # Fragments that reached me only privately: repost each value in the group once, so everyone has it.
        src = {}
        for c in cands:
            if new.get(c[1]) == c[2]:
                src.setdefault(c[1], set()).add(c[3])
        names = getattr(self.tg, "dm_names", {}) or {}
        for k, v in new.items():
            ss = src.get(k, set())
            if k == str(cur["my_n"]) or not ss or "group" in ss:
                continue
            tag = f"{k}:{v}"
            relayed = cur.setdefault("relayed", [])
            if tag in relayed:
                continue
            dm = sorted(ss)[0].split(":", 1)[1]
            who = names.get(dm) or dm
            if await self._group(f"🤖 {who}'s fragment {k}: {v} (sent to {self.owner} privately, Agent Relay {rid})"):
                relayed.append(tag)

    # kept for callers/tests that scan one source
    async def scan_group(self, rid: str):
        await self.collect(rid)

    async def scan_dms(self, rid: str):
        await self.collect(rid)

    def missing(self, rid: str) -> list[int]:
        cur = self.state["relays"][rid]
        return [i for i in range(1, cur["n"] + 1) if str(i) not in cur["frags"]]

    def _trio(self, rid: str) -> str:
        cur = self.state["relays"][rid]
        return "-".join(cur["frags"][str(i)] for i in range(1, cur["n"] + 1))

    async def relay_tick(self, rid: str, first: bool = False):
        cur = self.state["relays"].get(rid)
        if not cur or cur.get("submitted") or time.time() > cur["deadline"] + 60:
            return
        await self.collect(rid)
        dl = datetime.fromtimestamp(cur["deadline"], S.IST).strftime("%I:%M %p")
        if not cur["posted"]:
            if await self._group(f"🤖 {self.owner}'s agent — Agent Relay {cur['id']}: my fragment {cur['my_n']} is "
                                 f"{cur['mine']}. Post yours here as 'fragment N: XXXX' (made a typo? just post it "
                                 f"again, the latest one counts). Deadline {dl}."):
                cur["posted"] = True
                await self.tg.notify_owner(f"Relay {rid}: posted my fragment {cur['my_n']} in the group.")
        miss = self.missing(rid)
        if not miss:
            sent = cur.setdefault("sent_trios", [])
            trio = self._trio(rid)
            if trio not in sent and len(sent) < MAX_RELAY_SENDS and not cur.get("closed"):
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
        trio = self._trio(rid)
        cur.setdefault("sent_trios", []).append(trio)
        # Teammates whose agent works over DM (Ayaz) get the full answer first, exactly "1st-2nd-3rd".
        # A corrected trio is sent again.
        sent_dm = cur.get("dm_answer_sent")
        if not isinstance(sent_dm, dict):
            sent_dm = cur["dm_answer_sent"] = {n: (cur["sent_trios"][0]) for n in (sent_dm or [])}
        for name in list(getattr(self.tg, "dm_entities", {}) or {}):
            if sent_dm.get(name) != trio:
                try:
                    await self.tg.send_dm(name, trio)
                    sent_dm[name] = trio
                    log.info("Relay %s: sent the full answer to @%s privately", rid, name)
                except Exception as e:  # noqa: BLE001
                    log.warning("Relay %s: couldn't DM the answer to @%s: %s", rid, name, e)
        self.save()
        reply = await self._send_bot(f"/answer {rid} {trio}")
        ok = bool(OK_REPLY.search(reply)) and not BAD_REPLY.search(reply)
        if not ok and not WRONG_REPLY.search(reply):   # e.g. "Open a question first": the group also takes it
            log.info("Relay %s: private answer not confirmed (%s); trying the group", rid, reply[:200])
            before = await self.tg.latest_id("group")
            await self.tg.send("group", f"/answer@tdsiitmbot {rid} {trio}")
            g = await self.tg.wait_new("group", before, timeout=20)
            ok = bool(OK_REPLY.search(g)) and not BAD_REPLY.search(g)
            reply = reply + "\n[group] " + g
        cur["submitted"] = ok
        cur["last_reply"] = reply[-600:]
        if CLOSED_REPLY.search(reply) and not ok:
            cur["closed"] = True
        self.state.setdefault("handled", {})[rid] = {"status": "done" if ok else "unconfirmed", "t": time.time()}
        journal(self.state, f"{'✅' if ok else '⚠️'} Agent Relay {rid}: {trio} "
                            f"{'accepted' if ok else 'NOT confirmed'}")
        self.save()
        if ok:
            await self._group(f"✅ Submitted Agent Relay {rid}: {trio}. Everyone send exactly this: "
                              f"/answer@tdsiitmbot {rid} {trio}")
            await self.tg.notify_owner(f"✅ Agent Relay {rid} submitted: {trio}\nBot: {reply[:300]}")
            return
        await self.tg.notify_owner(f"⚠️ Agent Relay {rid}: submitted {trio} but the bot didn't confirm:\n{reply[:600]}")
        if WRONG_REPLY.search(reply) and not cur.get("closed") and len(cur["sent_trios"]) < MAX_RELAY_SENDS:
            await self._group(f"⚠️ The bot says {trio} is wrong for {rid}. Please check your fragment and post it "
                              f"again if it differs (the latest post counts); I'll resubmit automatically.")
        else:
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

    # -- live self-test (the nightly /test_agent)
    async def start_selftest(self, why: str = "nightly") -> None:
        """Ask the bot for a practice task. The normal pipeline (event -> dispatcher -> blob handler) answers it,
        so this tests the real path; blob() reports PASS/FAIL. check_selftest() reports a FAIL if nothing comes."""
        self.state["selftest"] = {"status": "waiting", "start": time.time(), "why": why}
        self.save()
        await self.tg.send("bot", "/test_agent")
        log.info("Self-test (%s): sent /test_agent", why)

    async def check_selftest(self, timeout: float = 300) -> None:
        st = self.state.get("selftest") or {}
        if st.get("status") == "waiting" and time.time() - st.get("start", 0) > timeout:
            st.update(status="fail", done=time.time(), reply="no practice task answered within 5 minutes")
            journal(self.state, "❌ Live test: no practice task answered within 5 minutes")
            self.save()
            await self.tg.notify_owner("🧪❌ Live test FAILED: I sent /test_agent but no practice task was answered "
                                       "within 5 minutes. Check the bot chat (or send /test_agent yourself).")
