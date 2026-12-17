"""Settings, read from environment variables (.env)."""
import os
from dataclasses import dataclass
from pathlib import Path


def _req(key: str) -> str:
    value = os.environ.get(key, "").strip()
    if not value:
        raise SystemExit(f"Missing {key}. Add it to your .env file (see .env.example).")
    return value


@dataclass
class Config:
    api_id: int
    api_hash: str
    llm_base_url: str
    llm_api_key: str
    model: str
    task_model: str
    ga6_model: str
    bot_username: str
    group: str  # numeric chat id or exact title; may be empty until login.py picks it
    data_dir: Path
    work_dir: Path
    games_check_hours: float
    max_steps: int
    max_sends_per_run: int
    group_sends_per_hour: int
    fallback_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    fallback_api_key: str = ""
    fallback_model: str = "gemini-3.5-flash-lite,gemini-3.5-flash,gemini-flash-latest"
    # GA6 chart: accuracy matters more than speed (the chart stays open for hours) -> strongest first
    ga6_fallback_model: str = "gemini-3.5-flash,gemini-flash-latest,gemini-3.5-flash-lite"
    # Teammates (Telegram usernames) whose private messages are read ONLY for Agent Relay fragments
    relay_dm_from: str = ""

    @property
    def session_path(self) -> Path:
        return self.data_dir / "telegram"  # Telethon adds ".session"

    @property
    def notes_path(self) -> Path:
        return self.data_dir / "notes.md"

    @property
    def state_path(self) -> Path:
        return self.data_dir / "state.json"

    def secrets(self) -> list[str]:
        """Values that must never be sent to any chat."""
        return [s for s in (self.api_hash, self.llm_api_key, self.fallback_api_key) if s and len(s) >= 8]


def load(require_llm: bool = True) -> Config:
    data_dir = Path(os.environ.get("DATA_DIR", "/data"))
    group = os.environ.get("P2_GROUP", "").strip()
    picked = data_dir / "p2_group.txt"
    if not group and picked.exists():
        group = picked.read_text().strip()
    return Config(
        api_id=int(_req("TELEGRAM_API_ID")),
        api_hash=_req("TELEGRAM_API_HASH"),
        llm_base_url=os.environ.get("LLM_BASE_URL", "https://aipipe.org/openai/v1"),
        llm_api_key=_req("AIPIPE_TOKEN") if require_llm else os.environ.get("AIPIPE_TOKEN", ""),
        model=os.environ.get("LLM_MODEL", "gpt-4.1-mini"),
        task_model=os.environ.get("LLM_TASK_MODEL", "gpt-5.4-mini"),
        ga6_model=os.environ.get("LLM_GA6_MODEL", "gpt-5.4-mini"),
        # Free backup LLM (OpenAI-compatible), used when AI Pipe's weekly budget is low or exhausted.
        fallback_base_url=os.environ.get("FALLBACK_BASE_URL",
                                         "https://generativelanguage.googleapis.com/v1beta/openai/"),
        fallback_api_key=os.environ.get("FALLBACK_API_KEY", "").strip(),
        # comma-separated: the first one that works is used
        fallback_model=os.environ.get("FALLBACK_MODEL", "gemini-3.5-flash-lite,gemini-3.5-flash,gemini-flash-latest"),
        ga6_fallback_model=os.environ.get("GA6_FALLBACK_MODEL",
                                          "gemini-3.5-flash,gemini-flash-latest,gemini-3.5-flash-lite"),
        relay_dm_from=os.environ.get("RELAY_DM_FROM", ""),
        bot_username=os.environ.get("BOT_USERNAME", "tdsiitmbot").lstrip("@"),
        group=group,
        data_dir=data_dir,
        work_dir=Path(os.environ.get("WORK_DIR", "/work")),
        games_check_hours=float(os.environ.get("GAMES_CHECK_HOURS", "3")),
        max_steps=int(os.environ.get("MAX_STEPS", "50")),
        max_sends_per_run=int(os.environ.get("MAX_SENDS_PER_RUN", "12")),
        group_sends_per_hour=int(os.environ.get("GROUP_SENDS_PER_HOUR", "8")),
    )
