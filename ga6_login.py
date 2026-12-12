"""Save a GA6 login for the server's watcher. Runs on YOUR computer.

Normal:  opens a Chrome window -> you sign in to GA6 -> login is saved to the given file.
--paste: if Google blocks sign-in in that window, paste your GA6 login from your own Chrome instead.
Usage: python ga6_login.py OUTPUT_FILE [--paste]
"""
import asyncio
import getpass
import json
import subprocess
import sys

URL = "https://exam.sanand.workers.dev/tds-2026-09-ga6"
ORIGIN = "https://exam.sanand.workers.dev"


def paste_mode(out: str):
    print("\nIn your normal Chrome, open GA6 (you should see 'You are logged in as ...').")
    print("Press Cmd+Option+J to open the Console, type this and press Enter:\n")
    print("    copy(localStorage.getItem('user'))\n")
    print("That copies your GA6 login. Now paste it here (it stays hidden) and press Enter.")
    value = getpass.getpass("GA6 login: ").strip()
    if not value or value == "null":
        sys.exit("Nothing pasted. Make sure you are logged in on GA6 and try again.")
    state = {"cookies": [], "origins": [{"origin": ORIGIN, "localStorage": [{"name": "user", "value": value}]}]}
    with open(out, "w") as f:
        json.dump(state, f)
    print("Saved.")


async def browser_mode(out: str):
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        opts = dict(headless=False, ignore_default_args=["--enable-automation"],
                    args=["--disable-blink-features=AutomationControlled"])
        try:
            browser = await p.chromium.launch(channel="chrome", **opts)
        except Exception:  # noqa: BLE001
            print("Google Chrome not usable here; installing a private Chromium (one time, ~150 MB)...")
            subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=True)
            browser = await p.chromium.launch(**opts)
        ctx = await browser.new_context()
        page = await ctx.new_page()
        await page.goto(URL)
        print("\nA new Chrome window opened on GA6.")
        print("Sign in there with your IITM Google account. I'll wait up to 10 minutes...")
        for _ in range(300):
            try:
                if "You are logged in as" in await page.inner_text("body"):
                    break
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(2)
        else:
            await browser.close()
            sys.exit("Timed out. If Google refused to sign in there, run:  bash ga6-login.sh --paste")
        await page.wait_for_timeout(2000)
        await ctx.storage_state(path=out)
        await browser.close()
        print("Signed in. Login saved.")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    if "--paste" in sys.argv:
        paste_mode(sys.argv[1])
    else:
        asyncio.run(browser_mode(sys.argv[1]))
