"""
Crystal Earn bot (@CrystalEarnBot) daily bonus claimer (Telethon).
Fully separate from main.py / rewardly.py / hkearn.py / tonclick.py -
its own file, secret and workflow. All private values come from
environment variables / GitHub Secrets.

Claims the "Bonus up to $X" once every 24h, with a safety buffer added
past the 24h mark so the bot's own cooldown never rejects an early claim.
"""
import asyncio
import os
import re
import sys
import time

from telethon import TelegramClient, errors, types
from telethon.sessions import StringSession
from telethon.tl.types import InputMessagesFilterPinned

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION = os.environ["SESSION_STRING"]
BOT = os.environ["CRYSTALEARN_BOT"].strip().lstrip("@")     # secret
GAP_SECONDS = 24 * 3600 + int(os.getenv("CRYSTAL_DELAY_SEC", "30"))  # 24h + safety buffer
RETRY_SECONDS = int(os.getenv("CRYSTAL_RETRY_SEC", "600"))   # retry gap if bot says "not yet"
LOG_KEEP = int(os.getenv("LOG_KEEP", "10"))

client = TelegramClient(StringSession(SESSION), API_ID, API_HASH)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# -------------------------------------------- single Saved Messages log
# ONE message, kept to the latest LOG_KEEP entries (edited every time).
LOG_MARK = "💎 Crystal Earn log"
ENTRY_SEP = "\n───\n"


async def find_marked(mark, search):
    for kwargs in ({"filter": InputMessagesFilterPinned}, {"search": search}, {}):
        try:
            async for m in client.iter_messages("me", limit=100 if not kwargs else 10, **kwargs):
                if m and (m.raw_text or "").startswith(mark):
                    return m
        except Exception:
            pass
    return None


async def push_log(text):
    stamp = time.strftime("%d %b %H:%M")
    entry = f"[{stamp}] {text}"
    existing = await find_marked(LOG_MARK, "Crystal Earn log")
    entries = []
    if existing:
        body = (existing.raw_text or "")[len(LOG_MARK):].strip()
        if body:
            entries = body.split(ENTRY_SEP)
    entries.append(entry)
    entries = entries[-LOG_KEEP:]
    full = f"{LOG_MARK}\n\n" + ENTRY_SEP.join(entries)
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


# ---------------------------------------------- persisted claim timing
STATE_MARK = "⏱ Crystal Earn state (managed by the script, do not edit)"


async def load_state():
    """Returns (last_claim_unix, next_attempt_unix); both 0 if never claimed."""
    m = await find_marked(STATE_MARK, "Crystal Earn state")
    last = nxt = 0
    if m:
        mm = re.search(r"last_claim=(\d+)", m.raw_text or "")
        if mm:
            last = int(mm.group(1))
        mm = re.search(r"next_attempt=(\d+)", m.raw_text or "")
        if mm:
            nxt = int(mm.group(1))
    return m, last, nxt


async def save_state(existing, last, nxt):
    text = f"{STATE_MARK}\nlast_claim={int(last)}\nnext_attempt={int(nxt)}"
    try:
        if existing:
            await client.edit_message("me", existing, text)
        else:
            await client.send_message("me", text)
    except errors.MessageNotModifiedError:
        pass
    except Exception as e:
        log("could not save state:", type(e).__name__)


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


async def open_bonus_menu():
    """Press the 'Crystal Earn 💎' reply-keyboard button."""
    btn = find_btn(await last_incoming(), ("crystal earn",), reply_kb=True)
    if not btn:
        prev = sig(await last_incoming())
        await client.send_message(BOT, "/start")
        await wait_change(prev, 15)
        btn = find_btn(await last_incoming(), ("crystal earn",), reply_kb=True)
    if not btn:
        raise RuntimeError("'Crystal Earn 💎' menu button not found")
    prev = sig(await last_incoming())
    await client.send_message(BOT, btn.text)
    return await wait_change(prev, 15) or await last_incoming()


async def main():
    await client.connect()
    if not await client.is_user_authorized():
        print("SESSION_STRING is invalid or expired")
        sys.exit(1)
    try:
        state_msg, last_claim, next_attempt = await load_state()
        now = time.time()
        if now < next_attempt:
            log(f"not due yet, {int(next_attempt - now)}s left")
            return

        m = await open_bonus_menu()
        bonus_btn = find_btn(m, ("bonus up to", "bonus"))
        if not bonus_btn:
            await push_log("⚠️ 'Bonus up to' button not found")
            await save_state(state_msg, last_claim, now + RETRY_SECONDS)
            return

        prev = sig(m)
        await safe_click(bonus_btn)
        result = await wait_change(prev, 15) or await last_incoming()
        text = (result.raw_text or "") if result else ""

        if re.search(r"congrat|received your bonus", text, re.I):
            mm = re.search(r"\$\s*([0-9]*\.[0-9]+|[0-9]+)", text)
            amount = f"${mm.group(1)}" if mm else text[:80]
            await push_log(f"✅ claimed bonus {amount}")
            log("claimed", amount)
            await save_state(state_msg, now, now + GAP_SECONDS)
        elif re.search(r"already|wait|come back|later|next bonus", text, re.I):
            # our own gap math let us try too early - back off and retry soon
            log("bot says not available yet, backing off")
            await push_log(f"⚠️ claim attempted too early:\n{text[:200]}")
            await save_state(state_msg, last_claim, now + RETRY_SECONDS)
        else:
            await push_log(f"⚠️ unexpected reply:\n{text[:250]}")
            await save_state(state_msg, last_claim, now + RETRY_SECONDS)
    except Exception as e:
        await push_log(f"⚠️ error: {e}")
        log("error:", e)
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
