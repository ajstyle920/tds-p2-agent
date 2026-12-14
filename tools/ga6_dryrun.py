"""Dry run of a GA6-style task through the REAL brain loop with the GA6 model, using a fake
chart and a fake publisher (nothing is posted anywhere). Run on the server:
    sudo /opt/tds-agent/venv/bin/python tools/ga6_dryrun.py [model]
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

for line in open(Path(__file__).resolve().parents[1] / ".env"):
    if "=" in line and not line.startswith("#"):
        k, v = line.strip().split("=", 1)
        os.environ.setdefault(k, v)

from openai import OpenAI  # noqa: E402

from agent import config as config_mod  # noqa: E402
from agent.brain import Brain  # noqa: E402
from agent.ga6 import GA6_TOOL_SPECS  # noqa: E402
from agent.tools import Guard  # noqa: E402
from model_test import make_charts, score  # noqa: E402


class FakeTG:
    entities = {"bot": None, "group": None}

    async def read(self, *a, **k):
        return ""

    async def notify_owner(self, text):
        pass


class FakeGA6:
    specs = GA6_TOOL_SPECS
    names = {s["function"]["name"] for s in GA6_TOOL_SPECS}
    prompt = "GA6 dry run: the question asks for the chart's data as a CSV published on GitHub, then the URL submitted."

    def __init__(self, b64):
        self.b64 = b64
        self.actions = []
        self.published = None
        self.submitted = None

    async def dispatch(self, name, args):
        if name == "ga6_read":
            return ("The chart without a CSV (1 mark)\nA chart is shown below. Recreate its data as a CSV file with "
                    "columns month,orders, publish it on GitHub, and paste the raw URL of the CSV here.\n"
                    "Structure: inputs: [{i:0, type:'url', placeholder:'https://raw.githubusercontent.com/...'}], buttons: ['Check']")
        if name == "ga6_screenshot":
            return {"text": "Screenshot attached below.", "image_b64": self.b64}
        if name == "ga6_html":
            return "<div><h3>The chart without a CSV</h3><img src='chart.png'><input type=url></div>"
        if name == "github_publish":
            self.published = args.get("files", [])
            return ("Pushed.\nchart.csv:\n  raw:   https://raw.githubusercontent.com/ajstyle920/tds-ga6-chart/main/"
                    + str(self.published[0].get("path")))
        if name == "github_wait":
            return f"Live: HTTP 200 at {args.get('url')}"
        if name == "ga6_fill_and_check":
            self.submitted = args.get("value")
            return "Card after Check:\nCorrect!"
        if name == "ga6_save":
            return "Saved. Score before 1.0, checked 2.0, saved now 2.0."
        return f"(dry run) {name} ok"


async def main():
    cfg = config_mod.load()
    cfg.data_dir = Path(tempfile.mkdtemp())
    cfg.work_dir = Path(tempfile.mkdtemp())
    model = sys.argv[1] if len(sys.argv) > 1 else cfg.ga6_model
    kind, labels, values, b64 = make_charts()[0]
    llm = OpenAI(base_url=cfg.llm_base_url, api_key=cfg.llm_api_key)
    fake = FakeGA6(b64)
    brain = Brain(cfg, FakeTG(), llm, lambda: Guard(cfg, {}), "Altaf")
    r = await brain.run("GA6 question 'The chart without a CSV' is OPEN now. Work fast.", model,
                        extra=fake, include_telegram=False)
    print("model used:", r["model"], "| steps:", r["steps"])
    print("summary:", r["summary"][:300])
    csv = (fake.published or [{}])[0].get("content", "")
    found, err = score(csv, labels, values) if csv else (0, None)
    print(f"published csv: {found}/{len(labels)} points, avg error {err if err is None else round(err, 2)}%")
    print("submitted:", fake.submitted)


if __name__ == "__main__":
    asyncio.run(main())
