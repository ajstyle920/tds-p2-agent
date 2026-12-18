"""GA6 watcher tests against a fake exam page in a real headless browser, plus a
local git remote for publishing. Run: python -m pytest -q tests/test_ga6.py"""
import asyncio
import importlib
import json
import subprocess
from pathlib import Path

import pytest

FAKE = """<!doctype html><html><body>
<header>Due Sun <span id=saved>Saved: 1 / 2 · 9 h ago</span> <span id=checked>Checked: 0</span>
<button id=checkall>Check all</button><button id=savetop>Save</button></header>
<p id=login>You are logged in as test@ds.study.iitm.ac.in.</p>
<nav><a href="#q1">Funny Singing Review (1 mark)</a><a href="#q2">The chart without a CSV (1 mark)</a></nav>
<div class=card id=q1><h3>Funny Singing Review (1 mark)</h3><p>Listen...</p><button>Check</button></div>
<div class=card id=q2><h3>The chart without a CSV (1 mark)</h3>
  <p>This question will open at odd hours.</p>
  <div id=status>No chart currently available. Best score: 0</div>
  <button id=refresh>Refresh status</button>
  <div id=area></div>
  <div id=fb></div>
  <button id=check>Check</button></div>
<button id=checkall2>Check all</button><button id=save>Save</button>
<script>
  let open = localStorage.getItem('open') === '1';
  document.getElementById('refresh').onclick = () => {
    if (localStorage.getItem('open') === '1') {
      document.getElementById('status').textContent = 'Chart open! Recreate the data and submit a GitHub URL. Best score: 0';
      document.getElementById('area').innerHTML = '<svg width=100 height=50><rect x=1 y=10 width=10 height=40 data-v=40></rect></svg><input id=ans placeholder="https://...">';
    }
  };
  document.getElementById('check').onclick = () => {
    const v = (document.getElementById('ans')||{}).value || '';
    document.getElementById('fb').textContent = v.includes('github') ? 'Correct!' : 'Wrong: need a GitHub URL';
    if (v.includes('github')) document.getElementById('checked').textContent = 'Checked: 2';
  };
  for (const id of ['checkall','checkall2']) document.getElementById(id).onclick = () => {
    if (!document.getElementById('checked').textContent.endsWith('2')) document.getElementById('checked').textContent = 'Checked: ' + (localStorage.getItem('lowcheck') ? '0' : '1');
  };
  for (const id of ['save','savetop']) document.getElementById(id).onclick = () => {
    const c = document.getElementById('checked').textContent.split(': ')[1];
    document.getElementById('saved').textContent = 'Saved: ' + c + ' / 2 · now';
  };
</script></body></html>"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    page = tmp_path / "ga6.html"
    page.write_text(FAKE)
    monkeypatch.setenv("GA6_URL", page.as_uri())
    monkeypatch.setenv("GA6_LOGIN_WAIT", "3")
    import agent.ga6 as ga6
    importlib.reload(ga6)
    from tests.test_agent import make_cfg
    cfg = make_cfg(tmp_path)
    cfg.data_dir.mkdir(parents=True)
    cfg.work_dir.mkdir(parents=True)
    return ga6, cfg, tmp_path


def run(coro):
    return asyncio.run(coro)


def test_poll_open_fill_check_save(env):
    ga6, cfg, _ = env

    async def go():
        gb = ga6.GA6Browser(cfg)
        await gb.start()
        try:
            st = await gb.poll()
            assert st["logged_in"] and not st["open"] and st["best"] == 0
            await gb.page.evaluate("localStorage.setItem('open','1')")
            st = await gb.poll()
            assert st["open"] and "Chart open" in st["text"] and "Funny Singing" not in st["text"]
            tools = ga6.GA6Tools(gb, ga6.Publisher(cfg), "Altaf")
            read = await tools.dispatch("ga6_read", {})
            assert "Recreate the data" in read and "'placeholder': 'https://...'" in read
            assert "data-v" in await tools.dispatch("ga6_html", {})
            shot = await tools.dispatch("ga6_screenshot", {})
            assert isinstance(shot, dict) and len(shot["image_b64"]) > 100
            bad = await tools.dispatch("ga6_fill_and_check", {"value": "nope"})
            assert "Wrong" in bad
            good = await tools.dispatch("ga6_fill_and_check", {"value": "https://ajstyle920.github.io/x/data.csv"})
            assert "Correct" in good
            saved = await tools.dispatch("ga6_save", {})
            assert "saved now 2.0" in saved, saved
            assert "Not a" not in await tools.dispatch("ga6_click", {"text": "Refresh status"})
        finally:
            await gb.stop()
    run(go())


def test_save_refuses_to_lower_score(env):
    ga6, cfg, _ = env

    async def go():
        gb = ga6.GA6Browser(cfg)
        await gb.start()
        try:
            await gb.page.evaluate("localStorage.setItem('lowcheck','1')")
            out = await ga6.GA6Tools(gb, ga6.Publisher(cfg)).dispatch("ga6_save", {})
            assert out.startswith("Not saving") and "Saved: 1 /" in await gb.page.inner_text("body")
        finally:
            await gb.stop()
    run(go())


def test_logged_out_detected(env, tmp_path):
    ga6, cfg, _ = env
    page = tmp_path / "ga6.html"
    page.write_text(FAKE.replace("You are logged in as", "Please sign in"))

    async def go():
        gb = ga6.GA6Browser(cfg)
        await gb.start()
        try:
            assert (await gb.poll())["logged_in"] is False
        finally:
            await gb.stop()
    run(go())


def test_storage_state_is_loaded(env):
    ga6, cfg, tmp = env
    (cfg.data_dir / "ga6_state.json").write_text(json.dumps({"cookies": [], "origins": []}))

    async def go():
        gb = ga6.GA6Browser(cfg)
        assert gb.has_login
        await gb.start()
        try:
            assert (await gb.poll())["logged_in"]
        finally:
            await gb.stop()
    run(go())


def test_publisher_pushes_to_remote(env, monkeypatch):
    ga6, cfg, tmp = env
    remote = tmp / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    seed = tmp / "seed"
    subprocess.run(["git", "clone", "-q", str(remote), str(seed)], check=True)
    (seed / "README.md").write_text("hi")
    subprocess.run("git add -A && git -c user.name=x -c user.email=x@x commit -qm init && git push -q origin HEAD:main",
                   shell=True, cwd=seed, check=True)
    (cfg.data_dir / "github_deploy_key").write_text("dummy")
    pub = ga6.Publisher(cfg)
    orig = pub._git

    async def git(*args, cwd=None):  # point the clone at the local bare repo
        if args[0] == "clone":
            args = ("clone", "-q", str(remote), str(pub.dir))
        return await orig(*args, cwd=cwd)
    pub._git = git
    (cfg.work_dir / "chart.png").write_bytes(b"\x89PNG fake")
    tools = ga6.GA6Tools(None, pub)
    out = run(tools.dispatch("github_publish", {"files": [
        {"path": "night/data.csv", "content": "x,y\n1,2\n"},
        {"path": "night/chart.png", "from_work_path": "chart.png"}]}))
    assert "Pushed." in out and "https://ajstyle920.github.io/tds-ga6-chart/night/data.csv" in out
    import re as _re
    sha = _re.search(r"commit: ([0-9a-f]{40})", out).group(1)
    assert f"https://github.com/ajstyle920/tds-ga6-chart/blob/{sha}/night/data.csv" in out
    assert "/blob/main/" not in out
    check = tmp / "check"
    subprocess.run(["git", "clone", "-q", str(remote), str(check)], check=True)
    assert (check / "night/data.csv").read_text() == "x,y\n1,2\n"
    assert (check / "night/chart.png").read_bytes() == b"\x89PNG fake"
    assert (check / ".nojekyll").exists()
    bad = run(tools.dispatch("github_publish", {"files": [{"path": "../evil", "content": "x"}]}))
    assert bad.startswith("Refused")
    bad = run(tools.dispatch("github_publish", {"files": [{"path": "a", "from_work_path": "/etc/passwd"}]}))
    assert "must be a file inside" in bad


def test_brain_passes_images_after_tool_results(env):
    """A GA6 screenshot must reach the model as an image message after all tool results."""
    ga6, cfg, _ = env
    from types import SimpleNamespace as NS
    from agent.brain import Brain
    from agent.tools import Guard
    from tests.test_agent import FakeTG, ScriptedLLM, tool_call

    class Extra:
        specs = ga6.GA6_TOOL_SPECS
        names = {"ga6_screenshot"}
        prompt = "GA6 context"
        actions = ["GA6 answered: x"]

        async def dispatch(self, name, args):
            return {"text": "shot", "image_b64": "QUJD"}
    llm = ScriptedLLM([[tool_call("ga6_screenshot", {}, 1), tool_call("save_note", {"note": "n"}, 2)],
                       [tool_call("finish", {"summary": "done"}, 3)]])
    r = run(Brain(cfg, FakeTG(), llm, lambda: Guard(cfg, {}), "A").run(
        "t", "gpt-5.4-mini", extra=Extra(), include_telegram=False))
    msgs = llm.seen[1]
    roles = [m["role"] for m in msgs]
    assert roles[-3:] == ["tool", "tool", "user"]
    assert msgs[-1]["content"][1]["image_url"]["url"] == "data:image/png;base64,QUJD"
    assert "GA6 context" in msgs[0]["content"] and "Recent @" not in msgs[1]["content"]
    assert r["actions"] == ["GA6 answered: x"]
    assert any(s["function"]["name"] == "github_publish" for s in llm.kwargs["tools"])


SUBMIT_PAGE = """<!doctype html><html><body>
<p>You are logged in as test@ds.study.iitm.ac.in.</p>
<div class=card><h3>The chart without a CSV (1 mark)</h3>
  <div id=status>Open now. Deadline: 18/12/2026, 4:43:00 am IST. Best score: 0</div>
  <div id=sub>No reports graded yet. No submissions recorded.</div>
  <label>GitHub report permalink</label>
  <input id=link type=url placeholder="https://github.com/user/repo/blob/COMMIT/report.json">
  <button id=submit>Submit and grade</button><div id=res></div>
  <button id=check>Check</button></div>
<script>
  window.clicked = [];
  document.getElementById('check').onclick = () => { window.clicked.push('check'); };
  document.getElementById('submit').onclick = () => {
    window.clicked.push('submit');
    const v = document.getElementById('link').value;
    setTimeout(() => { document.getElementById('res').textContent =
      /blob\\/[0-9a-f]{40}\\/report\\.json$/.test(v) ? '12/12 exact values. Best mark: 1. Saved automatically.'
                                                 : 'Invalid link: use the full commit ID.'; }, 3000);
  };
</script></body></html>"""


def test_chart_report_is_submitted_with_submit_and_grade_not_check(env, tmp_path, monkeypatch):
    """17-18 Dec: the agent pressed the generic 'Check' (which doesn't submit) and ran out of steps."""
    ga6, cfg, _ = env
    page = tmp_path / "submit.html"
    page.write_text(SUBMIT_PAGE)
    monkeypatch.setattr(ga6, "GA6_URL", page.as_uri())
    sha = "e54626da5da93d5cd2af63a1906791dfb4ea9d22"

    async def go():
        gb = ga6.GA6Browser(cfg)
        await gb.start()
        try:
            tools = ga6.GA6Tools(gb, ga6.Publisher(cfg), "Altaf")

            async def fake_publish(files, message="x"):
                return (f"Pushed.\ncommit: {sha}\nreport.json:\n  permalink (full commit ID; submit THIS ...): "
                        f"https://github.com/ajstyle920/tds-ga6-chart/blob/{sha}/report.json\n")

            async def fake_wait(url, contains=None, timeout=240):
                assert url == f"https://raw.githubusercontent.com/ajstyle920/tds-ga6-chart/{sha}/report.json"
                return "Live"
            tools.pub.publish = fake_publish
            type(tools.pub).available = property(lambda self: True)
            tools.t_github_wait = fake_wait
            out = await tools.dispatch("github_publish", {"files": [{"path": "report.json", "content": "{}"}]})
            assert "AUTO-SUBMITTED" in out and "12/12 exact values" in out, out
            assert await gb.page.evaluate("window.clicked") == ["submit"]
            assert tools.submitted.endswith(f"/blob/{sha}/report.json")
        finally:
            await gb.stop()
    run(go())
