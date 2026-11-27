"""
Generate a Telegram SESSION_STRING (run on PC/Termux: python gen_session.py).
In Google Colab use this instead (top-level await works there):

    !pip -q install telethon
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    async with TelegramClient(StringSession(), API_ID, "API_HASH") as c:
        print(c.session.save())

NEVER share or commit the printed string. It gives full access to your account.
"""
from telethon.sessions import StringSession
from telethon.sync import TelegramClient

api_id = int(input("API ID: ").strip())
api_hash = input("API HASH: ").strip()

with TelegramClient(StringSession(), api_id, api_hash) as c:
    print("\nSESSION_STRING (copy everything):\n")
    print(c.session.save())
