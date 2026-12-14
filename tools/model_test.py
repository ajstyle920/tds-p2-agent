"""Compare models on a GA6-style task: read a chart image, return its data as CSV via a tool call.
Run on the server:  sudo /opt/tds-agent/venv/bin/python tools/model_test.py
Prints accuracy and the cost of each call (from token usage x list price)."""
import base64
import io
import json
import os
import random
import re
import sys
import time

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from openai import OpenAI  # noqa: E402

PRICES = {  # USD per 1M tokens: input, cached input, output
    "gpt-5.4-mini": (0.75, 0.075, 4.50),
    "gpt-5.4": (2.50, 0.25, 15.00),
    "gpt-5.5": (5.00, 0.50, 30.00),
}


def env_token():
    for line in open(os.path.join(os.path.dirname(__file__), "..", ".env")):
        if line.startswith("AIPIPE_TOKEN="):
            return line.split("=", 1)[1].strip()
    sys.exit("no token")


def make_charts():
    rnd = random.Random(42)
    charts = []
    cats = ["Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov"]
    vals = [rnd.randint(120, 980) for _ in cats]
    fig, ax = plt.subplots(figsize=(7, 4))
    ax.bar(cats, vals, color="#4a7bd0")
    ax.set_title("Monthly orders"); ax.set_ylabel("Orders"); ax.grid(axis="y", alpha=.3)
    charts.append(("bar", cats, vals, fig))
    xs = list(range(2013, 2025))
    ys = [round(rnd.uniform(2, 9), 1) for _ in xs]
    fig, ax = plt.subplots(figsize=(7, 4))
    ax.plot(xs, ys, marker="o"); ax.set_title("Growth rate (%)"); ax.grid(alpha=.3)
    charts.append(("line", [str(x) for x in xs], ys, fig))
    out = []
    for kind, labels, values, fig in charts:
        buf = io.BytesIO(); fig.savefig(buf, format="png", dpi=110, bbox_inches="tight"); plt.close(fig)
        out.append((kind, labels, values, base64.b64encode(buf.getvalue()).decode()))
    return out


TOOL = [{"type": "function", "function": {
    "name": "record_values", "description": "Record the chart's data as CSV with a header row label,value.",
    "parameters": {"type": "object", "properties": {"csv": {"type": "string"}}, "required": ["csv"]}}}]


def score(csv_text, labels, values):
    got = {}
    for row in csv_text.strip().splitlines()[1:]:
        parts = [p.strip() for p in row.split(",")]
        if len(parts) >= 2:
            try:
                got[parts[0]] = float(re.sub(r"[^\d.\-]", "", parts[1]))
            except ValueError:
                pass
    errs = [abs(got[l] - v) / max(abs(v), 1e-9) for l, v in zip(labels, values) if l in got]
    found = len(errs)
    return found, (sum(errs) / found * 100 if found else None)


def main():
    llm = OpenAI(base_url="https://aipipe.org/openai/v1", api_key=env_token())
    charts = make_charts()
    models = sys.argv[1:] or list(PRICES)
    print(f"{'model':14} {'chart':5} {'points':>6} {'avg err %':>9} {'sec':>5} {'in tok':>7} {'out tok':>7} {'cost $':>8}")
    total = {}
    for m in models:
        for kind, labels, values, b64 in charts:
            t = time.time()
            try:
                r = llm.chat.completions.create(model=m, tools=TOOL, tool_choice="auto", messages=[
                    {"role": "system", "content": "You extract exact data from charts. Use the tool."},
                    {"role": "user", "content": [
                        {"type": "text", "text": "Read this chart and record every data point as CSV (label,value). Be as precise as you can."},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}]}])
            except Exception as e:  # noqa: BLE001
                print(f"{m:14} {kind:5} ERROR {str(e)[:120]}"); continue
            dt = time.time() - t
            msg = r.choices[0].message
            csv_text = json.loads(msg.tool_calls[0].function.arguments)["csv"] if msg.tool_calls else (msg.content or "")
            found, err = score(csv_text, labels, values)
            u = r.usage
            cached = getattr(getattr(u, "prompt_tokens_details", None), "cached_tokens", 0) or 0
            pi, pc, po = PRICES.get(m, (0, 0, 0))
            cost = ((u.prompt_tokens - cached) * pi + cached * pc + u.completion_tokens * po) / 1e6
            total[m] = total.get(m, 0) + cost
            errs = f"{err:.1f}" if err is not None else "-"
            print(f"{m:14} {kind:5} {found:>3}/{len(labels):<2} {errs:>9} {dt:5.1f} {u.prompt_tokens:7} {u.completion_tokens:7} {cost:8.4f}")
    print("total cost per model:", {k: round(v, 4) for k, v in total.items()})


if __name__ == "__main__":
    main()
