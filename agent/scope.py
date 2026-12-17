"""Which bot questions the agent may answer.

The owner answers normal questions himself. The agent only handles questions meant for
"while you sleep": odd-hour or short-deadline ones. Everything here is plain code, so the
model never decides scope.

In scope if ANY of:   arrives 23:00-08:00 IST · deadline < 12 h after it opens ·
                      text says the human is offline ("Your human should be asleep", "Agent, are you awake?")
Always out of scope:  Participation Guess / forecasts / predictions · deadline >= 24 h after it opens
Always in scope:      the unmarked /test_agent practice task
"""
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
NIGHT_START, NIGHT_END = 23, 8          # 11 PM .. 8 AM IST
SHORT_DEADLINE_H, MULTI_DAY_H = 12, 24

OFFLINE = re.compile(
    r"your human (?:should be|is) (?:asleep|sleeping|offline)|are you awake|"
    r"while your human (?:sleeps|is asleep)|human should be sleeping", re.I)
JUDGMENT = re.compile(r"participation|\bguess\b|forecast|predict", re.I)
AGENT_TEST = re.compile(r"^\s*Agent test\b", re.I | re.M)
GAMES_LIST = re.compile(r"Total marks earned:", re.I)
MONTHS = ("january february march april may june july august september october november december").split()
MONTH_RE = "|".join(f"{m[:3].capitalize()}(?:{m[3:]})?" for m in MONTHS)   # "Dec" or "December"



@dataclass
class Scope:
    """What one agent run is allowed to work on."""
    kind: str                      # "question" | "ga6"
    key: str = ""                  # question id (e.g. awake-b043e95f54) or title
    title: str = ""
    text: str = ""                 # the question's own text (answer ids must appear here)
    start_msg_id: int = 0          # bot message that opened this question
    allow_group: bool = False
    practice: bool = False
    agent_acted: bool = False      # set once the agent itself has sent something for this question


# Wording of the owner's own judgment flows (Participation Guess prediction/insurance/lock), which often
# don't repeat the question's name. The agent never replies to these.
PROTECTED_FLOW = re.compile(r"participation|prediction|insurance|winning range|\bguess\b", re.I)


@dataclass
class Verdict:
    in_scope: bool
    reason: str
    title: str
    marks: str
    deadline: datetime | None
    key: str
    extra: dict = field(default_factory=dict)


def ist(dt: datetime) -> datetime:
    return dt.astimezone(IST) if dt.tzinfo else dt.replace(tzinfo=IST)


def is_night(dt: datetime) -> bool:
    h = ist(dt).hour
    return h >= NIGHT_START or h < NIGHT_END


def title_and_marks(text: str) -> tuple[str, str]:
    if re.search(r"\brelay-[0-9a-f]{6,}", text, re.I) and re.search(r"fragment", text, re.I):
        m = re.search(r"Agent Relay[^\n]*?([\d.]+)\s*marks?", text)
        return "Agent Relay", (m.group(1) if m else "1")
    first = next((l.strip() for l in text.strip().splitlines() if l.strip()), "")
    first = re.sub(r"^[^\w(]*(?:New question:\s*)?", "", first)   # "🆕 New question: X · 1 mark" -> "X · 1 mark"
    m = re.match(r"(.+?)\s*(?:\(|—|-|·)\s*([\d.]+)\s*marks?\)?\s*$", first)
    if m:
        return m.group(1).strip(" —-·"), m.group(2)
    return first[:80], ""


def question_key(text: str, title: str) -> str:
    m = (re.search(r"/answer(?:@\w+)?\s+([A-Za-z][\w-]*)", text) or re.search(r"submit to ([A-Za-z][\w-]*)", text)
         or re.search(r"/open(?:@\w+)?\s+([A-Za-z][\w-]*)", text))
    if m:
        return m.group(1)
    return re.sub(r"\W+", "-", title.lower()).strip("-")[:60] or "unknown"


def parse_deadline(text: str, ref: datetime) -> datetime | None:
    """Best-effort deadline from bot wording. Returns an IST datetime or None."""
    ref = ist(ref)
    m = re.search(r"\b(?:within|in the next|in)\s+(\d+(?:\.\d+)?)\s*(minutes?|mins?|hours?|hrs?)\b", text, re.I)
    if m:
        n = float(m.group(1))
        return ref + (timedelta(minutes=n) if m.group(2).lower().startswith("m") else timedelta(hours=n))
    m = re.search(
        rf"(?:by|before|until|till|closes?(?: at| on)?|deadline:?|ends?)\s+(?:the\s+)?(?:end of\s+)?"
        rf"(?:(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day,?\s+)?(\d{{1,2}})\s+({MONTH_RE})(?:,?\s+(\d{{4}}))?"
        rf"(?:,?\s*(?:at\s+)?(EOD|(\d{{1,2}})(?::(\d{{2}}))?\s*(AM|PM)))?", text, re.I)
    if m:
        day, mon = int(m.group(1)), [x[:3] for x in MONTHS].index(m.group(2).lower()[:3]) + 1
        year = int(m.group(3)) if m.group(3) else ref.year
        if m.group(5):
            hh = int(m.group(5)) % 12 + (12 if m.group(7).upper() == "PM" else 0)
            mm = int(m.group(6) or 0)
        else:
            hh, mm = 23, 59
        dt = datetime(year, mon, day, hh, mm, tzinfo=IST)
        if dt < ref - timedelta(days=180):
            dt = dt.replace(year=year + 1)
        return dt
    m = re.search(r"(?:by|before|until|closes? at|ends? at|open until)\s+(\d{1,2})(?::(\d{2}))?\s*(AM|PM)", text, re.I)
    if m:
        hh = int(m.group(1)) % 12 + (12 if m.group(3).upper() == "PM" else 0)
        dt = ref.replace(hour=hh, minute=int(m.group(2) or 0), second=0, microsecond=0)
        return dt if dt > ref else dt + timedelta(days=1)
    m = re.search(r"end of (Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day", text, re.I)
    if m:
        names = ["mon", "tues", "wednes", "thurs", "fri", "satur", "sun"]
        delta = (names.index(m.group(1).lower()) - ref.weekday()) % 7
        return (ref + timedelta(days=delta)).replace(hour=23, minute=59, second=0, microsecond=0)
    return None


def classify(text: str, opened_at: datetime) -> Verdict:
    title, marks = title_and_marks(text)
    key = question_key(text, title)
    deadline = parse_deadline(text, opened_at)
    hours = (deadline - ist(opened_at)).total_seconds() / 3600 if deadline else None

    def v(ok, why):
        return Verdict(ok, why, title, marks, deadline, key)

    if AGENT_TEST.search(text):
        return v(True, "unmarked /test_agent practice task")
    if JUDGMENT.search(title) or JUDGMENT.search(key):
        return v(False, "judgment/forecast question (Participation Guess etc.)")
    if hours is not None and hours >= MULTI_DAY_H:
        return v(False, f"multi-day question (deadline {hours:.0f} h after opening)")
    if OFFLINE.search(text):
        return v(True, "question says your human is offline")
    if hours is not None and hours < SHORT_DEADLINE_H:
        return v(True, f"short deadline ({hours:.1f} h)")
    if is_night(opened_at):
        return v(True, "arrived between 11 PM and 8 AM IST")
    return v(False, "daytime question without a short deadline")


def is_question(text: str) -> bool:
    """A new question announcement (not a reply in a flow, not a /games list)."""
    if GAMES_LIST.search(text) or not text.strip():
        return False
    first = text.strip().splitlines()[0]
    return bool(re.search(r"[\d.]+\s*marks?\)?\s*$", first) or AGENT_TEST.search(text)
                or re.search(r"/answer(?:@\w+)?\s+[A-Za-z][\w-]*\s+\S", text))


def games_items(text: str) -> list[dict]:
    """Parse a /games reply into items: title, marks, status line."""
    items = []
    lines = [l.strip() for l in text.splitlines()]
    i = 0
    while i < len(lines):
        m = re.match(r"(.+?) · ([\d.]+) marks?$", lines[i])
        if m and i + 1 < len(lines):
            items.append({"title": m.group(1).strip(), "marks": m.group(2), "status": lines[i + 1]})
            i += 2   # the next line is this item's status (e.g. "Completed · 0 marks"), not an item
            continue
        i += 1
    return items


def reply_options(bot_text: str) -> list[str]:
    """Explicit choices the bot offers, e.g. 'Reply 0.50 or 0.' -> ['0.50', '0'], 'Reply LOCK to ...' -> ['LOCK']."""
    opts = []
    for m in re.finditer(r"\bReply\s+(?!with\b|to\b|here\b)([A-Za-z0-9.±+\-]+(?:\s*(?:,|or)\s*[A-Za-z0-9.±+\-]+)*)",
                         bot_text):
        for o in re.split(r"\s*(?:,|\bor\b)\s*", m.group(1)):
            o = o.strip().rstrip(".")
            if o:
                opts.append(o)
    return opts


SUCCESS = re.compile(r"\bCorrect\b|\brecorded\b|\bcompleted\b|✅|\blocked\b|\bsubmitted\b(?! yet)|\baccepted\b", re.I)
PENDING = re.compile(r"Not submitted yet|Open a question from Games|\bReply\s+(?!with\b)\S|\bWrong\b|\bIncorrect\b|try again", re.I)


def flow_state(latest_bot_text: str) -> str:
    """'done', 'pending' or 'unknown' for the latest bot message of a flow."""
    if not latest_bot_text:
        return "unknown"
    if PENDING.search(latest_bot_text) and not re.search(r"^\s*✅", latest_bot_text):
        return "pending"
    if SUCCESS.search(latest_bot_text):
        return "done"
    return "unknown"
