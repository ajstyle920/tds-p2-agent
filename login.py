"""One-time Telegram login + pick your P2 group. Run on the server:

    docker compose run --rm agent python login.py

Telegram asks for your phone number, the login code it sends you, and your
2-step-verification password if you have one. Type them here yourself.
They go straight to Telegram; the session file stays in ./data on your server.
"""
import asyncio

from telethon import TelegramClient

from agent import config as config_mod


async def main():
    cfg = config_mod.load(require_llm=False)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(cfg.session_path), cfg.api_id, cfg.api_hash,
                            device_model="TDS P2 agent", app_version="1.0")
    await client.start()  # interactive: phone, code, 2FA password
    me = await client.get_me()
    print(f"\nLogged in as {me.first_name} (@{me.username}).")

    bot = await client.get_entity(cfg.bot_username)
    print(f"Found bot @{cfg.bot_username}.")

    groups = []
    async for d in client.iter_dialogs():
        if d.is_group:
            groups.append(d)
    # Groups that contain the course bot are almost certainly the P2 group.
    likely = []
    for d in groups[:80]:
        try:
            async for _ in client.iter_participants(d.entity, search=cfg.bot_username, limit=1):
                likely.append(d)
                break
        except Exception:  # noqa: BLE001
            pass
    choices = likely or groups
    if not choices:
        print("No groups found. Set P2_GROUP in .env later.")
    else:
        label = "Groups that contain the bot" if likely else "Your groups"
        print(f"\n{label}:")
        for i, d in enumerate(choices, 1):
            print(f"  {i}. {d.name}  (id {d.id})")
        pick = input("\nNumber of your P2 group (Enter for 1): ").strip() or "1"
        g = choices[int(pick) - 1]
        (cfg.data_dir / "p2_group.txt").write_text(str(g.id))
        print(f"Saved P2 group: {g.name}")

    await client.send_message(bot, "/notifications on")
    print("Sent /notifications on to the bot.")
    print("\nDone. Now start the agent:  docker compose up -d")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
