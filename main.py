"""
Telegram task runner (Telethon).
Every private value (API keys, session, bot username) comes from environment
variables / GitHub Secrets. Nothing private is stored in this file.
"""
import asyncio
import os
import random
import re
import sys
import time
import traceback
from urllib.parse import parse_qs, urljoin, urlparse

import aiohttp
from telethon import TelegramClient, errors, types
from telethon.sessions import StringSession
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import ImportChatInviteRequest

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION = os.environ["SESSION_STRING"]
BOT = os.environ["TARGET_BOT"].strip().lstrip("@")      # secret
JITTER = int(os.getenv("JITTER_MAX", "600"))            # random start delay (sec)
MAX_TASKS = int(os.getenv("MAX_TASKS", "15"))           # max tasks per section per run
DEBUG = os.getenv("DEBUG", "0") == "1"
MAX_RUNTIME = int(os.getenv("MAX_RUNTIME", "1200"))  # stop starting new tasks after this many seconds
START = time.time()

NO_TASK_WORDS = ("no more", "no ads", "no tasks", "not available", "no new")
DONE_WORDS = ("joined", "started", "visited", "done", "verify", "check")
UA = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36"
}

client = TelegramClient(StringSession(SESSION), API_ID, API_HASH)
stats = {}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- helpers
def buttons(m):
    if not m or not m.buttons:
        return []
    return [b for row in m.buttons for b in row]


def has_inline(m):
    return bool(m) and isinstance(m.reply_markup, types.ReplyInlineMarkup)


def find_btn(m, words, reply_kb=None):
    for b in buttons(m):
        if reply_kb is not None:
            is_kb = isinstance(b.button, types.KeyboardButton)
            if is_kb != reply_kb:
                continue
        t = b.text.lower()
        if any(w in t for w in words):
            return b
    return None


async def find_recent_btn(words, limit=8):
    for m in await client.get_messages(BOT, limit=limit):
        if m.out:
            continue
        b = find_btn(m, words)
        if b:
            return b
    return None


def sig(m):
    return (m.id, m.edit_date, m.raw_text) if m else None


def describe(m):
    if not m:
        return "(no message)"
    bs = " | ".join(
        f"{b.text}{' -> url' if b.url else ''}" for b in buttons(m)
    )
    return f"TEXT: {(m.raw_text or '')[:500]}\nBUTTONS: {bs or '-'}"


async def report(text, m=None):
    msg = f"⚠️ {text}"
    if m is not None:
        msg += "\n" + describe(m)
    log("problem reported to Saved Messages")
    try:
        await client.send_message("me", msg[:4000])
    except Exception:
        pass


async def last_incoming(peer=BOT):
    for m in await client.get_messages(peer, limit=8):
        if not m.out:
            return m
    return None


async def wait_change(prev, timeout=25):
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


async def press_check(m):
    """Anti-bot check: several ✖️ buttons and one ✔️ -> press the ✔️."""
    if not m:
        return m
    bs = buttons(m)
    if any(("✖" in b.text or "❌" in b.text) for b in bs):
        ok = [b for b in bs if ("✔" in b.text or "✅" in b.text)]
        if ok:
            log("check message found, pressing ✔️")
            await safe_click(ok[0])
            await asyncio.sleep(2)
            return await last_incoming()
    return m


def no_task(m):
    if not has_inline(m):
        return True
    t = (m.raw_text or "").lower()
    return any(w in t for w in NO_TASK_WORDS)


# ---------------------------------------------------------------- links
def parse_tg(url):
    u = urlparse(url)
    q = parse_qs(u.query)
    if u.scheme == "tg":
        if "domain" in q:
            return "user", q["domain"][0], q.get("start", [None])[0]
        if "invite" in q:
            return "invite", q["invite"][0], None
        return None
    path = u.path.strip("/")
    if path.startswith("+"):
        return "invite", path[1:], None
    if path.startswith("joinchat/"):
        return "invite", path.split("/", 1)[1], None
    if path:
        return "user", path.split("/")[0], q.get("start", [None])[0]
    return None


TG_RE = re.compile(r"^(https?://(t|telegram)\.me/|tg://)", re.I)


async def resolve_tg(url):
    """Follow redirects manually until a t.me / tg:// link appears."""
    if TG_RE.match(url):
        return url
    cur = url
    async with aiohttp.ClientSession(headers=UA) as s:
        for _ in range(6):
            async with s.get(
                cur, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=20)
            ) as r:
                loc = r.headers.get("Location")
                if not loc:
                    return cur
                cur = urljoin(cur, loc)
                if TG_RE.match(cur):
                    return cur
    return cur


async def visit(url):
    try:
        async with aiohttp.ClientSession(headers=UA) as s:
            async with s.get(
                url, allow_redirects=True, timeout=aiohttp.ClientTimeout(total=30)
            ) as r:
                await r.read()
    except Exception as e:
        log("visit request error (continuing):", type(e).__name__)
    wait = random.randint(35, 65)
    log(f"staying on site {wait}s")
    await asyncio.sleep(wait)


async def join_channel(url):
    p = parse_tg(await resolve_tg(url))
    if not p:
        raise RuntimeError("first button is not a Telegram link")
    kind, val, _ = p
    try:
        if kind == "invite":
            await client(ImportChatInviteRequest(val))
        else:
            await client(JoinChannelRequest(await client.get_entity(val)))
    except errors.UserAlreadyParticipantError:
        pass
    except errors.FloodWaitError as e:
        await asyncio.sleep(e.seconds + 2)
        raise


async def first_link(m):
    """URL of the 1st button. If it is a callback button, click it and look
    for a URL button in the bot's answer."""
    b = buttons(m)[0]
    if b.url:
        return b.url, m
    prev = sig(m)
    await safe_click(b)
    m2 = await wait_change(prev, 15) or await last_incoming()
    for x in buttons(m2):
        if x.url:
            return x.url, m2
    return None, m2


# ---------------------------------------------------------------- menu
_menu_cache = {}
_sent_start = False


async def find_menu_btn(keyword):
    for m in await client.get_messages(BOT, limit=40):
        if m.out:
            continue
        b = find_btn(m, [keyword], reply_kb=True)
        if b:
            return b
    return None


async def open_menu(keyword):
    """Press a main-menu button. /start is sent only if the menu keyboard
    cannot be found, and at most once per run."""
    global _sent_start
    text = _menu_cache.get(keyword)
    if not text:
        btn = await find_menu_btn(keyword)
        if not btn and not _sent_start:
            _sent_start = True
            prev = sig(await last_incoming())
            await client.send_message(BOT, "/start")
            await wait_change(prev, 20)
            btn = await find_menu_btn(keyword)
        if not btn:
            raise RuntimeError(f"menu button '{keyword}' not found")
        text = btn.text
        _menu_cache[keyword] = text
    prev = sig(await last_incoming())
    await client.send_message(BOT, text)
    m = await wait_change(prev, 25)
    return await press_check(m)


# ---------------------------------------------------------------- handlers
async def h_visit(m):
    url, _ = await first_link(m)
    if not url:
        raise RuntimeError("no link on first button")
    await visit(url)
    await asyncio.sleep(random.randint(3, 6))
    b = await find_recent_btn(("visited", "verify", "check", "done"))
    if b:
        await safe_click(b)


async def h_channel(m):
    url, _ = await first_link(m)
    if not url:
        raise RuntimeError("no link on first button")
    await join_channel(url)
    await asyncio.sleep(random.randint(3, 6))
    b = await find_recent_btn(("joined", "done", "verify", "check"))
    if not b:
        raise RuntimeError("'Joined' button not found")
    await safe_click(b)
    await asyncio.sleep(3)


def extract_tg_link(m):
    """Find a t.me link in the message text (hyperlink) or in its buttons."""
    if not m:
        return None
    try:
        for ent, txt in m.get_entities_text():
            if isinstance(ent, types.MessageEntityTextUrl) and TG_RE.match(ent.url or ""):
                return ent.url
            if isinstance(ent, types.MessageEntityUrl) and TG_RE.match(txt or ""):
                return txt
    except Exception:
        pass
    for b in buttons(m):
        if b.url and TG_RE.match(b.url):
            return b.url
    return None


async def bot_reply(name, after_id, timeout=25):
    """Wait for a new incoming message from bot `name` (returns the newest)."""
    end = time.time() + timeout
    while time.time() < end:
        await asyncio.sleep(2)
        new = [x for x in await client.get_messages(name, limit=5)
               if not x.out and x.id > after_id]
        if new:
            await asyncio.sleep(2)  # let multi-message replies finish
            new = [x for x in await client.get_messages(name, limit=5)
                   if not x.out and x.id > after_id]
            return new[0]           # newest first
    return None


async def start_bot(link):
    """Open a t.me/<bot>?start=<param> link: send /start <param> to that bot."""
    p = parse_tg(await resolve_tg(link))
    if not p or p[0] != "user":
        raise RuntimeError("link is not a bot link")
    _, name, start = p
    sent = await client.send_message(name, f"/start {start}" if start else "/start")
    return name, await bot_reply(name, sent.id)


async def h_bot(m):
    btns = buttons(m)
    # step 1: "Start the Bot" button -> open that bot and send /start
    start_btn = next((b for b in btns if b.url and "start" in b.text.lower()), None) \
        or next((b for b in btns if b.url), None)
    if not start_btn:
        raise RuntimeError("'Start the Bot' button not found")
    await start_bot(start_btn.url)
    await asyncio.sleep(random.randint(2, 4))

    # step 2: back on the reward bot, press "Started"
    started = find_btn(m, ["started"])
    if not started:
        raise RuntimeError("'Started' button not found")
    prev = sig(await last_incoming())
    await safe_click(started)
    task2 = await wait_change(prev, 20) or await last_incoming()

    # step 3: message "FORWARD a message from that bot" has a link -> open it
    link = extract_tg_link(task2) or extract_tg_link(await last_incoming())
    if not link:
        raise RuntimeError("forward-task link not found")
    name, reply = await start_bot(link)
    if not reply:  # bot did not answer again: use its latest message
        old = [x for x in await client.get_messages(name, limit=10) if not x.out]
        reply = old[0] if old else None
    if not reply:
        raise RuntimeError("no message received from the bot")

    # step 4: forward that bot's message to the reward bot
    await client.forward_messages(BOT, reply)
    await asyncio.sleep(random.randint(3, 5))


SECTIONS = [
    ("Visit Sites", "visit sites", h_visit),
    ("Join Channels", "join channels", h_channel),
    ("Join Bots", "join bots", h_bot),
]


async def run_section(name, keyword, handler):
    done, last = 0, None
    for _ in range(MAX_TASKS):
        if time.time() - START > MAX_RUNTIME:
            log(f"[{name}] time limit reached, stopping this run")
            break
        m = await open_menu(keyword)
        if no_task(m):
            log(f"[{name}] no more tasks")
            break
        key = (m.id, m.raw_text)
        if key == last:
            await report(f"[{name}] same task again, stopping", m)
            break
        last = key
        try:
            await handler(m)
            done += 1
            log(f"[{name}] task {done} done")
        except Exception as e:
            await report(f"[{name}] error: {e}", m)
            break
        await asyncio.sleep(random.randint(3, 8))
    stats[name] = done


async def main():
    delay = random.randint(0, JITTER)
    log(f"random start delay {delay}s")
    await asyncio.sleep(delay)
    await client.connect()
    if not await client.is_user_authorized():
        print("SESSION_STRING is invalid or expired")
        sys.exit(1)
    try:
        for name, kw, h in SECTIONS:
            try:
                await run_section(name, kw, h)
            except Exception:
                await report(f"[{name}] crashed:\n{traceback.format_exc()[-1500:]}")
        log("summary:", stats)
        if DEBUG:
            await client.send_message("me", f"✅ Run finished: {stats}")
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
