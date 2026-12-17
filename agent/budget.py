"""AI Pipe's budget is $2 per rolling 7 days. Keep it for P2; never let GA6 or anything else burn it.

Rules
- P2 questions: AI Pipe while at least P2_MIN dollars are left, else the free backup LLM.
- GA6: the free backup LLM first. AI Pipe only if a key for the backup is missing AND more than
  GA6_RESERVE dollars are left (so P2 always keeps a reserve). Never the expensive model.
- A 429 / "Usage $x / $2" from AI Pipe marks it exhausted for an hour.
"""
import logging
import time

import httpx

log = logging.getLogger("budget")

P2_MIN = 0.10
GA6_RESERVE = 0.80


class Budget:
    def __init__(self, cfg):
        self.cfg = cfg
        self._left: float | None = None
        self._at = 0.0
        self._exhausted_until = 0.0

    @property
    def has_fallback(self) -> bool:
        return bool(self.cfg.fallback_api_key)

    def mark_exhausted(self, seconds: float = 3600):
        self._exhausted_until = time.time() + seconds
        self._left, self._at = 0.0, time.time()

    async def aipipe_left(self) -> float | None:
        """Dollars left in AI Pipe's rolling weekly budget (None if unknown)."""
        if time.time() < self._exhausted_until:
            return 0.0
        if time.time() - self._at < 120:
            return self._left
        try:
            async with httpx.AsyncClient(timeout=20) as c:
                r = await c.get(self.cfg.llm_base_url.split("/openai")[0] + "/usage",
                                headers={"Authorization": f"Bearer {self.cfg.llm_api_key}"})
            d = r.json()
            limit = float(d.get("limit", 2.0))
            self._left = limit - float(d["cost"])
        except Exception as e:  # noqa: BLE001
            log.warning("Couldn't read AI Pipe usage: %s", e)
            self._left = None
        self._at = time.time()
        return self._left

    async def pick(self, kind: str) -> tuple[str, str] | None:
        """-> (provider, model) for a run of this kind ('p2' or 'ga6'), or None = don't run."""
        left = await self.aipipe_left()
        if kind == "ga6":
            if self.has_fallback:
                return "fallback", getattr(self.cfg, "ga6_fallback_model", self.cfg.fallback_model).split(",")[0].strip()
            if left is not None and left >= GA6_RESERVE:
                return "aipipe", self.cfg.task_model
            return None
        if left is None or left >= P2_MIN:
            return "aipipe", self.cfg.task_model
        if self.has_fallback:
            return "fallback", self.cfg.fallback_model.split(",")[0].strip()
        return "aipipe", self.cfg.model   # last resort; will likely be refused

    async def status_line(self) -> str:
        left = await self.aipipe_left()
        a = f"AI Pipe ${left:.2f} left this week" if left is not None else "AI Pipe budget unknown"
        b = f"backup LLM {self.cfg.fallback_model.split(',')[0].strip()} ready" if self.has_fallback else "NO backup LLM key"
        return f"{a}; {b}"
