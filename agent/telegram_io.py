"""Thin wrapper around Telethon. The agent only talks to three chats:
"bot" (@tdsiitmbot), "group" (your P2 group) and Saved Messages (owner log)."""
import asyncio
from datetime import timezone
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
CHATS = ("bot", "group")


USER_ACTIVE_MINUTES = 30


class TelegramIO:
    def __init__(self, client, bot_entity, group_entity, me, state: dict | None = None):
        self.client = client
        self.entities = {"bot": bot_entity, "group": group_entity}
        # Teammates whose PRIVATE messages are read for Agent Relay fragments only (RELAY_DM_FROM).
        # Deliberately not in CHATS: the LLM tools can never read or write these chats.
        self.dm_entities: dict = {}
        self.dm_names: dict = {}
        self.me = me
        self.last_seen = {"bot": 0, "group": 0}
        self._names: dict[int, str] = {}
        # Ids of messages the AGENT sent, so the owner's own messages can be told apart.
        self.state = state if state is not None else {}
        self.state.setdefault("agent_sent_ids", [])

    def entity(self, chat: str):
        if chat not in CHATS:
            raise ValueError(f"chat must be one of {CHATS}")
        ent = self.entities[chat]
        if ent is None:
            raise ValueError("P2 group is not configured yet (run login.py or set P2_GROUP).")
        return ent

    async def _name(self, msg) -> str:
        sid = msg.sender_id
        if sid is None:
            return "channel"
        if sid == self.me.id:
            return "ME"
        if sid in self._names:
            return self._names[sid]
        try:
            s = await msg.get_sender()
            name = getattr(s, "username", None)
            name = "@" + name if name else " ".join(
                x for x in (getattr(s, "first_name", ""), getattr(s, "last_name", "")) if x
            ) or str(sid)
        except Exception:
            name = str(sid)
        self._names[sid] = name
        return name

    async def format(self, msg) -> str:
        when = msg.date.replace(tzinfo=timezone.utc).astimezone(IST).strftime("%d %b %H:%M IST")
        head = f"#{msg.id} [{when}] {await self._name(msg)}"
        if msg.reply_to_msg_id:
            head += f" (reply to #{msg.reply_to_msg_id})"
        if getattr(msg, "edit_date", None):
            head += " (edited)"
        lines = [head + ":", (msg.message or "").strip()]
        if msg.file is not None:
            lines.append(f"  [attachment: {msg.file.name or msg.file.mime_type} {msg.file.size or ''} bytes]")
        if msg.buttons:
            rows = [" ".join(f"[{b.text}]" for b in row) for row in msg.buttons]
            lines.append("  buttons: " + " | ".join(rows))
        return "\n".join(l for l in lines if l)

    def _seen(self, chat: str, msgs):
        for m in msgs:
            self.last_seen[chat] = max(self.last_seen[chat], m.id)

    async def read(self, chat: str, limit: int = 20) -> str:
        msgs = await self.client.get_messages(self.entity(chat), limit=max(1, min(limit, 60)))
        msgs = list(reversed([m for m in msgs if m]))
        self._seen(chat, msgs)
        return "\n\n".join([await self.format(m) for m in msgs]) or "(no messages)"

    async def recent(self, chat: str, limit: int = 50) -> list[tuple[bool, str]]:
        """(sent by me?, text) for the latest `limit` messages, newest first. Doesn't mark them seen."""
        msgs = await self.client.get_messages(self.entity(chat), limit=max(1, min(limit, 100)))
        return [(bool(m.out or m.sender_id == self.me.id), m.message or "") for m in msgs if m]

    async def recent_full(self, chat: str, limit: int = 80) -> list[dict]:
        """Latest messages, newest first: id, me (my account), agent (sent by this agent), text, ts.
        ts is the EDIT time when a message was edited, so a corrected post counts as the newer one."""
        msgs = await self.client.get_messages(self.entity(chat), limit=max(1, min(limit, 100)))
        mine = set(self.state.get("agent_sent_ids", []))
        out = []
        for m in msgs:
            if not m:
                continue
            when = getattr(m, "edit_date", None) or m.date
            out.append({"id": m.id, "me": bool(m.out or m.sender_id == self.me.id), "agent": m.id in mine,
                        "text": m.message or "", "ts": when.timestamp() if when else 0.0})
        return out

    async def send_dm(self, name: str, text: str) -> int:
        """Send a message in the private chat with a relay teammate (used only to hand back the Relay answer)."""
        ent = self.dm_entities.get(name)
        if ent is None:
            raise ValueError(f"@{name} is not a relay teammate")
        msg = await self.client.send_message(ent, text)
        return msg.id

    async def recent_dm(self, name: str, limit: int = 30) -> list[tuple[bool, str, float]]:
        """(sent by me?, text, unix time) of the latest messages in the private chat with a relay teammate."""
        ent = self.dm_entities.get(name)
        if ent is None:
            return []
        msgs = await self.client.get_messages(ent, limit=max(1, min(limit, 100)))
        return [(bool(m.out or m.sender_id == self.me.id), m.message or "", m.date.timestamp() if m.date else 0.0)
                for m in msgs if m]

    async def latest_id(self, chat: str) -> int:
        msgs = await self.client.get_messages(self.entity(chat), limit=1)
        return msgs[0].id if msgs else 0

    async def wait_new(self, chat: str, after_id: int, timeout: float = 20, settle: float = 3) -> str:
        """Wait for replies after `after_id` (e.g. the bot's answer). Returns formatted text."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        found = []
        while loop.time() < end:
            await asyncio.sleep(2)
            msgs = await self.client.get_messages(self.entity(chat), min_id=after_id, limit=20)
            new = [m for m in msgs if m and m.sender_id != self.me.id]
            if new:
                await asyncio.sleep(settle)  # bots often send several messages
                msgs = await self.client.get_messages(self.entity(chat), min_id=after_id, limit=20)
                found = list(reversed([m for m in msgs if m and m.sender_id != self.me.id]))
                break
        self._seen(chat, found)
        if not found:
            return "(no reply yet)"
        return "\n\n".join([await self.format(m) for m in found])

    async def send(self, chat: str, text: str, reply_to: int | None = None) -> int:
        msg = await self.client.send_message(self.entity(chat), text, reply_to=reply_to)
        ids = self.state["agent_sent_ids"]
        ids.append(msg.id)
        del ids[:-300]
        self._seen(chat, [msg])
        return msg.id

    async def owner_active(self, minutes: int = USER_ACTIVE_MINUTES) -> bool:
        """True if the owner (not the agent) messaged the bot in the last `minutes`.
        A bare /test_agent from the owner is a request FOR the agent, so it doesn't count."""
        from datetime import datetime, timedelta, timezone
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        mine = set(self.state.get("agent_sent_ids", []))
        msgs = await self.client.get_messages(self.entity("bot"), limit=40)
        for m in msgs:
            if not m or m.date.replace(tzinfo=timezone.utc) < cutoff:
                break
            if m.out and m.id not in mine and (m.message or "").strip().lower() != "/test_agent":
                return True
        return False

    async def message_text(self, chat: str, message_id: int) -> str:
        msg = await self.client.get_messages(self.entity(chat), ids=int(message_id))
        return (msg.message or "") if msg else ""

    async def latest_incoming(self, chat: str = "bot") -> tuple[int, str]:
        """Id and text of the newest message NOT sent by us."""
        msgs = await self.client.get_messages(self.entity(chat), limit=10)
        for m in msgs:
            if m and m.sender_id != self.me.id:
                return m.id, m.message or ""
        return 0, ""

    async def click(self, chat: str, message_id: int, button_text: str) -> str:
        ent = self.entity(chat)
        msg = await self.client.get_messages(ent, ids=message_id)
        if not msg or not msg.buttons:
            return f"Message #{message_id} has no buttons."
        before = await self.latest_id(chat)
        try:
            result = await msg.click(text=button_text)
        except Exception as e:  # noqa: BLE001
            return f"Click failed: {e}"
        extra = ""
        if isinstance(result, str):  # URL button
            extra = f"Button opened URL: {result}\n"
        elif result is not None and getattr(result, "message", None):
            extra = f"Bot popup: {result.message}\n"
        await asyncio.sleep(2)
        updated = await self.client.get_messages(ent, ids=message_id)
        out = extra + "Clicked message now reads:\n" + (await self.format(updated) if updated else "(deleted)")
        new = await self.wait_new(chat, before, timeout=10)
        return out + "\n\nNew messages:\n" + new

    async def download(self, chat: str, message_id: int, dest_dir: Path) -> str:
        msg = await self.client.get_messages(self.entity(chat), ids=message_id)
        if not msg or msg.file is None:
            return f"Message #{message_id} has no attachment."
        dest_dir.mkdir(parents=True, exist_ok=True)
        path = await msg.download_media(file=str(dest_dir) + "/")
        return f"Saved to {path}"

    async def notify_owner(self, text: str) -> None:
        await self.client.send_message("me", "🤖 P2 agent: " + text[:3900])
