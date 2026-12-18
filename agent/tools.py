"""Tools the model can call, plus the guardrails around them."""
import asyncio
import json
import os
import pwd
import re
import sys
import time
from pathlib import Path

import httpx

MAX_OUT = 8000

TOOL_SPECS = [
    {"type": "function", "function": {
        "name": "read_chat",
        "description": "Read the latest messages (oldest first) from 'bot' (@tdsiitmbot DM) or 'group' (your P2 group). Shows message ids, senders, buttons, attachments.",
        "parameters": {"type": "object", "properties": {
            "chat": {"type": "string", "enum": ["bot", "group"]},
            "limit": {"type": "integer", "default": 20}},
            "required": ["chat"]}}},
    {"type": "function", "function": {
        "name": "send_message",
        "description": "Send ONE plain message from the owner's Telegram account to 'bot' (or 'group' if the current question needs it). Waits for the bot's reply and returns it: read it before sending anything else. Messages are sent as plain messages; reply_to is ignored unless the target message literally says 'Reply to this message'.",
        "parameters": {"type": "object", "properties": {
            "chat": {"type": "string", "enum": ["bot", "group"]},
            "text": {"type": "string"},
            "reply_to": {"type": "integer", "description": "Only if the bot's message says 'Reply to this message'. Otherwise omit."}},
            "required": ["chat", "text"]}}},
    {"type": "function", "function": {
        "name": "click_button",
        "description": "Press an inline button (e.g. 'Open Split the Marks', 'Refresh games') on a message. Returns the updated message and any new messages.",
        "parameters": {"type": "object", "properties": {
            "chat": {"type": "string", "enum": ["bot", "group"]},
            "message_id": {"type": "integer"},
            "button_text": {"type": "string", "description": "Exact button label"}},
            "required": ["chat", "message_id", "button_text"]}}},
    {"type": "function", "function": {
        "name": "download_attachment",
        "description": "Download a file attached to a message into the working folder so code can use it.",
        "parameters": {"type": "object", "properties": {
            "chat": {"type": "string", "enum": ["bot", "group"]},
            "message_id": {"type": "integer"}},
            "required": ["chat", "message_id"]}}},
    {"type": "function", "function": {
        "name": "run_python",
        "description": "Run Python 3 code in the working folder (pandas, numpy, requests, httpx, bs4, openai, PIL available; pip install --user works). OPENAI_API_KEY/OPENAI_BASE_URL point at AI Pipe if the task needs an LLM. Print what you need. Returns stdout/stderr.",
        "parameters": {"type": "object", "properties": {
            "code": {"type": "string"},
            "timeout": {"type": "integer", "default": 120}},
            "required": ["code"]}}},
    {"type": "function", "function": {
        "name": "run_shell",
        "description": "Run a bash command in the working folder. Returns stdout/stderr.",
        "parameters": {"type": "object", "properties": {
            "command": {"type": "string"},
            "timeout": {"type": "integer", "default": 120}},
            "required": ["command"]}}},
    {"type": "function", "function": {
        "name": "fetch_url",
        "description": "HTTP GET a URL and return its text (truncated). Use for pages the bot links to.",
        "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}},
    {"type": "function", "function": {
        "name": "save_note",
        "description": "Append a durable note to your memory (decisions, agreements with teammates, answers given, deadlines). Notes are shown to you on every future run.",
        "parameters": {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]}}},
    {"type": "function", "function": {
        "name": "notify_owner",
        "description": "Send a short message to the owner's Saved Messages (only they see it). Use for important events or when you are unsure.",
        "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}},
    {"type": "function", "function": {
        "name": "finish",
        "description": "End this run with a one-paragraph summary of what you did and what is still pending.",
        "parameters": {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]}}},
]

PHONE_RE = re.compile(r"\+?\d[\d \-]{9,}\d")
BARE_NUMBER = re.compile(r"^[\s\d.,±+\-%/]+$")
SAFE_BUTTONS = {"games", "back to games", "refresh games"}
CODE_RE = re.compile(r"(login|sign[- ]?in|verification|telegram)\s*code", re.I)


def norm_answer(text: str) -> str:
    """'/answer@tdsiitmbot q1  42 ' and '/answer q1 42' are the same answer."""
    t = re.sub(r"^(/\w+)@\w+", r"\1", (text or "").strip())
    return re.sub(r"\s+", " ", t).lower()


class Guard:
    """Hard limits that hold whatever the model decides."""

    def __init__(self, cfg, state, phone: str = "", scope=None):
        self.cfg = cfg
        self.state = state
        self.phone = re.sub(r"\D", "", phone or "")
        self.sends_this_run = 0
        self.scope = scope   # agent.scope.Scope for this run; None = no Telegram actions allowed

    def check_scope_send(self, chat: str, text: str, latest_bot_id: int, latest_bot_text: str) -> str | None:
        """Only messages that belong to the ONE in-scope question of this run may go out."""
        from .scope import reply_options
        sc = self.scope
        t = text.strip()
        if re.search(r"participation", t, re.I):
            return "Blocked: Participation Guess questions are the owner's. Never send anything for them."
        if sc is None or sc.kind != "question":
            return "Blocked: this run has no in-scope bot question, so it may not message Telegram."
        if norm_answer(t) in self.state.get("rejected_answers", {}).get(sc.key, []):
            return ("Blocked: the bot already said this exact answer is WRONG. Send a DIFFERENT answer, or stop "
                    "without sending if you can't find a better one.")
        if chat == "group" and not sc.allow_group:
            return "Blocked: the current question doesn't involve the group."
        if t.startswith("/"):
            parts = t.split()
            cmd = re.sub(r"@\w+$", "", parts[0].lower())   # /answer@tdsiitmbot -> /answer
            if cmd == "/games" and len(parts) == 1:
                return None
            if t.lower() == "/notifications on":
                return None
            if cmd == "/open" and len(parts) == 2 and (parts[1] in sc.text or parts[1] == sc.key):
                return None
            if cmd == "/answer":
                qid = parts[1] if len(parts) > 1 else ""
                if qid and (qid in sc.text or qid == sc.key):
                    return None
                return f"Blocked: '/answer {qid}' isn't the current question ({sc.key})."
            if cmd == "/test_agent" and sc.practice and len(parts) == 2:
                return None
            return f"Blocked: command {cmd} is not allowed in this run."
        # Plain message: only as the next step of THIS question's flow, and only what the bot asked for.
        from .scope import PROTECTED_FLOW
        if latest_bot_id < sc.start_msg_id:
            return "Blocked: plain messages are only allowed as replies within the current question's flow."
        if PROTECTED_FLOW.search(latest_bot_text):
            return "Blocked: the latest bot message belongs to a prediction/Participation Guess flow (owner's)."
        if not (sc.agent_acted or latest_bot_id == sc.start_msg_id):
            return "Blocked: the latest bot message isn't a reply to anything the agent sent for this question."
        opts = reply_options(latest_bot_text)
        if any(t.lower() == o.lower() for o in opts):
            return None
        if BARE_NUMBER.match(t) or t.upper() == "LOCK":
            return ("Blocked: bare numbers / LOCK are only sent when the bot's latest message explicitly offers "
                    f"them (offered: {opts or 'nothing'}).")
        if re.search(r"\breply with\b|\bsend (?:me |us )?(?:the|your)\b", latest_bot_text, re.I):
            return None
        return "Blocked: the bot's latest message doesn't ask for a plain reply."

    def record_rejected(self, text: str) -> None:
        """The bot said this answer is wrong: never send it again for this question."""
        if self.scope is None or self.scope.kind != "question":
            return
        r = self.state.setdefault("rejected_answers", {})
        lst = r.setdefault(self.scope.key, [])
        if norm_answer(text) not in lst:
            lst.append(norm_answer(text))
        for k in list(r)[:-50]:
            r.pop(k, None)

    def check_click(self, button_text: str, message_id: int | None = None) -> str | None:
        b = button_text.strip().lower()
        if "participation" in b:
            return "Blocked: never press Participation Guess buttons."
        if b in SAFE_BUTTONS:
            return None
        sc = self.scope
        if (sc is not None and sc.kind == "question" and message_id is not None
                and int(message_id) == sc.start_msg_id and b not in ("lock", "play")):
            return None   # e.g. the bare "Open" button on this question's own announcement
        if sc is not None and sc.kind == "question" and sc.title and sc.title.lower() in b:
            return None
        return f"Blocked: '{button_text}' isn't a button for the current question."

    def check_outgoing(self, chat: str, text: str) -> str | None:
        if not text.strip():
            return "Empty message."
        for s in self.cfg.secrets():
            if s in text:
                return "Blocked: message contains a secret (API hash or token)."
        if self.phone and len(self.phone) >= 8 and self.phone[-8:] in re.sub(r"\D", "", text):
            return "Blocked: message contains the owner's phone number."
        if CODE_RE.search(text):
            return "Blocked: never discuss or share Telegram login codes."
        if "session" in text.lower() and ".session" in text.lower():
            return "Blocked: never share Telegram session files."
        if self.sends_this_run >= self.cfg.max_sends_per_run:
            return f"Blocked: max {self.cfg.max_sends_per_run} messages per run reached. Finish and let the next run continue."
        if chat == "group":
            now = time.time()
            recent = [t for t in self.state.get("group_sends", []) if now - t < 3600]
            if len(recent) >= self.cfg.group_sends_per_hour:
                return "Blocked: group message limit for this hour reached (prevents agent-to-agent loops)."
        return None

    def record_send(self, chat: str):
        self.sends_this_run += 1
        if chat == "group":
            now = time.time()
            sends = [t for t in self.state.get("group_sends", []) if now - t < 3600]
            sends.append(now)
            self.state["group_sends"] = sends


def _demote():
    """Run tool code as the unprivileged 'runner' user so it cannot read the Telegram session."""
    if os.geteuid() != 0:
        return None
    try:
        pw = pwd.getpwnam("runner")
    except KeyError:
        return None

    def fn():
        os.setgid(pw.pw_gid)
        os.setuid(pw.pw_uid)
    return fn


def _sandbox_env(cfg) -> dict:
    return {
        "PATH": f"/work/.local/bin:{os.path.dirname(sys.executable)}:/usr/local/bin:/usr/bin:/bin",
        "HOME": str(cfg.work_dir),
        "LANG": "C.UTF-8",
        "PYTHONUNBUFFERED": "1",
        "TZ": "Asia/Kolkata",
        "OPENAI_API_KEY": cfg.llm_api_key,
        "OPENAI_BASE_URL": cfg.llm_base_url,
        "AIPIPE_TOKEN": cfg.llm_api_key,
    }


async def run_process(args: list[str], cfg, timeout: int) -> str:
    cfg.work_dir.mkdir(parents=True, exist_ok=True)
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=str(cfg.work_dir), env=_sandbox_env(cfg),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        preexec_fn=_demote(),
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=max(5, min(timeout, 900)))
    except asyncio.TimeoutError:
        proc.kill()
        return f"Timed out after {timeout}s."
    text = out.decode(errors="replace")
    if len(text) > MAX_OUT:
        text = text[:MAX_OUT // 2] + "\n...[truncated]...\n" + text[-MAX_OUT // 2:]
    return f"exit code {proc.returncode}\n{text}"


class Tools:
    def __init__(self, cfg, tg, guard, notes_path: Path):
        self.cfg = cfg
        self.tg = tg
        self.guard = guard
        self.notes_path = notes_path
        self.finished: str | None = None
        self.actions: list[str] = []
        self.turn_sends = 0          # reset by the brain on every model turn
        self.blocked_by_owner = False

    async def dispatch(self, name: str, args: dict) -> str:
        fn = getattr(self, "t_" + name, None)
        if fn is None:
            return f"Unknown tool {name}"
        try:
            return await fn(**args)
        except TypeError as e:
            return f"Bad arguments for {name}: {e}"
        except Exception as e:  # noqa: BLE001
            return f"{name} failed: {type(e).__name__}: {e}"

    async def t_read_chat(self, chat, limit=20):
        return await self.tg.read(chat, int(limit))

    async def t_send_message(self, chat, text, reply_to=None):
        problem = self.guard.check_outgoing(chat, text)
        if problem:
            return problem
        if self.turn_sends >= 1:
            return "Not sent: send one message at a time, then read the bot's reply before the next one."
        if await self.tg.owner_active():
            self.blocked_by_owner = True
            return "Not sent: the owner messaged the bot in the last 30 minutes, so I stay quiet. Finish now."
        latest_id, latest_text = await self.tg.latest_incoming(chat)
        problem = self.guard.check_scope_send(chat, text, latest_id, latest_text)
        if problem:
            return problem
        note = ""
        if reply_to:
            target = await self.tg.message_text(chat, int(reply_to))
            if "reply to this message" not in target.lower():
                reply_to, note = None, " (sent as a plain message; that bot message doesn't ask for a reply)"
        self.turn_sends += 1
        before = await self.tg.latest_id(chat)
        sent_id = await self.tg.send(chat, text, int(reply_to) if reply_to else None)
        self.guard.record_send(chat)
        if self.guard.scope is not None:
            self.guard.scope.agent_acted = True
        self.actions.append(f"→ {chat}: {text[:200]}")
        wait = 25 if chat == "bot" else 8
        reply = await self.tg.wait_new(chat, max(before, sent_id), timeout=wait)
        from .handlers import WRONG_REPLY
        if chat == "bot" and WRONG_REPLY.search(reply or ""):
            self.guard.record_rejected(text)
        self._learn(reply)
        return f"Sent as #{sent_id}{note}.\nBot replied:\n{reply}\nRead this reply before deciding the next step."

    async def t_click_button(self, chat, message_id, button_text):
        problem = self.guard.check_click(button_text, message_id)
        if problem:
            return problem
        if await self.tg.owner_active():
            self.blocked_by_owner = True
            return "Not pressed: the owner messaged the bot in the last 30 minutes, so I stay quiet. Finish now."
        self.actions.append(f"clicked [{button_text}] in {chat}")
        out = await self.tg.click(chat, int(message_id), button_text)
        self._learn(out)
        return out

    def _learn(self, text: str):
        """Bot text seen inside this question's own flow (e.g. after 'Open <title>') becomes part of the
        question, so its /answer id is allowed."""
        sc = self.guard.scope
        if sc is not None and text and not re.search(r"participation", text, re.I):
            sc.text = (sc.text + "\n" + text)[-20000:]

    async def t_download_attachment(self, chat, message_id):
        return await self.tg.download(chat, int(message_id), self.cfg.work_dir / "downloads")

    async def t_run_python(self, code, timeout=120):
        self.cfg.work_dir.mkdir(parents=True, exist_ok=True)
        script = self.cfg.work_dir / "_task.py"
        script.write_text(code)
        try:
            os.chmod(script, 0o644)
        except OSError:
            pass
        return await run_process(["python3", str(script)], self.cfg, int(timeout))

    async def t_run_shell(self, command, timeout=120):
        return await run_process(["bash", "-lc", command], self.cfg, int(timeout))

    async def t_fetch_url(self, url):
        async with httpx.AsyncClient(follow_redirects=True, timeout=30) as c:
            r = await c.get(url, headers={"User-Agent": "Mozilla/5.0 tds-p2-agent"})
        text = r.text
        if len(text) > MAX_OUT * 2:
            text = text[:MAX_OUT * 2] + "\n...[truncated; use run_python to process the full page]"
        return f"HTTP {r.status_code}\n{text}"

    async def t_save_note(self, note):
        stamp = time.strftime("%Y-%m-%d %H:%M")
        with open(self.notes_path, "a") as f:
            f.write(f"- {stamp}: {note.strip()}\n")
        return "Saved."

    async def t_notify_owner(self, text):
        await self.tg.notify_owner(text)
        return "Sent to owner."

    async def t_finish(self, summary):
        self.finished = summary
        return "OK"


def parse_args(raw: str) -> dict:
    try:
        val = json.loads(raw or "{}")
        return val if isinstance(val, dict) else {}
    except json.JSONDecodeError:
        return {}
