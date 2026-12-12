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
        "description": "Send a message from the owner's Telegram account to 'bot' or 'group'. Use reply_to when the bot says 'Reply to this message to submit'. Waits for and returns any reply, so you can verify the result.",
        "parameters": {"type": "object", "properties": {
            "chat": {"type": "string", "enum": ["bot", "group"]},
            "text": {"type": "string"},
            "reply_to": {"type": "integer", "description": "Message id to reply to (optional)"}},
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
CODE_RE = re.compile(r"(login|sign[- ]?in|verification|telegram)\s*code", re.I)


class Guard:
    """Hard limits that hold whatever the model decides."""

    def __init__(self, cfg, state, phone: str = ""):
        self.cfg = cfg
        self.state = state
        self.phone = re.sub(r"\D", "", phone or "")
        self.sends_this_run = 0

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
        before = await self.tg.latest_id(chat)
        sent_id = await self.tg.send(chat, text, int(reply_to) if reply_to else None)
        self.guard.record_send(chat)
        self.actions.append(f"→ {chat}: {text[:200]}")
        wait = 25 if chat == "bot" else 8
        reply = await self.tg.wait_new(chat, max(before, sent_id), timeout=wait)
        return f"Sent as #{sent_id}.\nReplies:\n{reply}"

    async def t_click_button(self, chat, message_id, button_text):
        self.actions.append(f"clicked [{button_text}] in {chat}")
        return await self.tg.click(chat, int(message_id), button_text)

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
