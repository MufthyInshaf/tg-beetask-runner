"""
Rewardly Mystery Box claimer (Telethon) - fully separate from main.py.
Run every 5 minutes by its own cron-job.org job / GitHub workflow.
All private values come from environment variables / GitHub Secrets.
"""
import asyncio
import os
import sys
import time

from telethon import TelegramClient, errors, types
from telethon.sessions import StringSession
from telethon.tl.types import InputMessagesFilterPinned

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION = os.environ["SESSION_STRING"]
BOT = os.environ["REWARDLY_BOT"].strip().lstrip("@")   # secret
LOG_KEEP = int(os.getenv("LOG_KEEP", "2500"))
LOG_MARK = "📦 Rewardly log"

client = TelegramClient(StringSession(SESSION), API_ID, API_HASH)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------- single log msg
async def find_log_msg():
    for kwargs in ({"filter": InputMessagesFilterPinned}, {"search": "Rewardly log"}, {}):
        try:
            async for m in client.iter_messages("me", limit=100 if not kwargs else 10, **kwargs):
                if m and (m.raw_text or "").startswith(LOG_MARK):
                    return m
        except Exception:
            pass
    return None


async def write_log(line):
    existing = await find_log_msg()
    old = (existing.raw_text or "")[len(LOG_MARK):].strip() if existing else ""
    stamp = time.strftime("%d %b %H:%M")
    text = f"{old}\n[{stamp}] {line}" if old else f"[{stamp}] {line}"
    if len(text) > LOG_KEEP:
        text = text[-LOG_KEEP:]
        i = text.find("\n[")
        if i != -1:
            text = text[i + 1:]
    full = f"{LOG_MARK}\n\n{text}"
    try:
        if existing:
            await client.edit_message("me", existing, full)
        else:
            msg = await client.send_message("me", full)
            try:
                await client.pin_message("me", msg, notify=False)
            except Exception:
                pass
    except errors.MessageNotModifiedError:
        pass
    except Exception as e:
        log("could not update the log message:", type(e).__name__)


# ---------------------------------------------------------------- helpers
def buttons(m):
    if not m or not m.buttons:
        return []
    return [b for row in m.buttons for b in row]


def find_btn(m, words, reply_kb=None):
    for b in buttons(m):
        if reply_kb is not None and isinstance(b.button, types.KeyboardButton) != reply_kb:
            continue
        if any(w in b.text.lower() for w in words):
            return b
    return None


def sig(m):
    return (m.id, m.edit_date, m.raw_text) if m else None


async def last_incoming():
    for m in await client.get_messages(BOT, limit=8):
        if not m.out:
            return m
    return None


async def wait_change(prev, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        await asyncio.sleep(1.5)
        m = await last_incoming()
        if sig(m) != prev:
            return m
    return None


async def safe_click(b):
    try:
        await b.click()
    except (errors.BotResponseTimeoutError, asyncio.TimeoutError):
        pass


async def open_box_menu():
    """Press the 'Mystery Box' reply-keyboard button."""
    btn = find_btn(await last_incoming(), ("mystery box",), reply_kb=True)
    if not btn:
        prev = sig(await last_incoming())
        await client.send_message(BOT, "/start")
        await wait_change(prev, 15)
        btn = find_btn(await last_incoming(), ("mystery box",), reply_kb=True)
    if not btn:
        raise RuntimeError("'Mystery Box' menu button not found")
    prev = sig(await last_incoming())
    await client.send_message(BOT, btn.text)
    return await wait_change(prev, 15) or await last_incoming()


async def main():
    await client.connect()
    if not await client.is_user_authorized():
        print("SESSION_STRING is invalid or expired")
        sys.exit(1)
    try:
        m = await open_box_menu()
        open_btn = find_btn(m, ("open mystery box",))
        if not open_btn:
            await write_log("⚠️ 'Open Mystery Box' button not found")
            log("button not found")
            return
        prev = sig(m)
        await safe_click(open_btn)
        result = await wait_change(prev, 15) or await last_incoming()
        text = (result.raw_text or "") if result else ""

        if "oops" in text.lower() or "haven't waited" in text.lower():
            log("not ready yet, skipping")   # not logged every 5 min to avoid spam
            return

        if "contains" in text.lower() or "+0" in text or "earned" in text.lower():
            import re
            mm = re.search(r"\+?\s*([0-9]*\.[0-9]+|[0-9]+)\s*([A-Za-z]{2,6})", text)
            if mm:
                await write_log(f"✅ claimed {mm.group(1)} {mm.group(2).upper()}")
                log("claimed", mm.group(1), mm.group(2).upper())
            else:
                await write_log("✅ claimed (amount not parsed)\n" + text[:200])
                log("claimed, amount not parsed")
        else:
            await write_log("⚠️ unexpected reply:\n" + text[:300])
            log("unexpected reply")
    except Exception as e:
        await write_log(f"⚠️ error: {e}")
        log("error:", e)
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
