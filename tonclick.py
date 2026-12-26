"""
TON Click Bot task runner (Telethon). Replacement for the (shutting down)
HK Earn automation. Fully separate from main.py, rewardly.py and hkearn.py -
its own file, secret and workflow, so it cannot affect those bots.
All private values come from environment variables / GitHub Secrets.

Automates: Visit sites, Message Bots.
(Join chats and Open webapps are left out for now.)
"""
import asyncio
import os
import random
import re
import sys
import time
from urllib.parse import parse_qs, urlparse

from telethon import TelegramClient, errors, types
from telethon.sessions import StringSession
from telethon.tl.types import InputMessagesFilterPinned

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION = os.environ["SESSION_STRING"]
BOTS = [x.strip().lstrip("@") for x in os.environ["TONCLICK_BOT"].split(",") if x.strip()]  # secret, comma separated
MAX_TASKS = int(os.getenv("MAX_TASKS", "10"))
MAX_RUNTIME = int(os.getenv("MAX_RUNTIME", "900"))         # 15 min budget
VISIT_WAIT = int(os.getenv("VISIT_WAIT", "150"))           # ~2.5 min
VISIT_MAX_WAIT = int(os.getenv("VISIT_MAX_WAIT", "200"))
LOG_KEEP = int(os.getenv("LOG_KEEP", "10"))                # entries to keep

TG_RE = re.compile(r"^(https?://(t|telegram)\.me/|tg://)", re.I)
UA = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36"
}

client = TelegramClient(StringSession(SESSION), API_ID, API_HASH)
START = time.time()
stats = {}
CUR_BOT = None          # the bot being processed right now (fully serial, no concurrency)


def bot():
    return CUR_BOT


def bot_label():
    """Short private label for the log, e.g. TON / SOL, from the bot username."""
    return re.sub(r"(?i)click|robot|bot", "", bot()).strip().upper() or bot()


def log(*a):
    print(time.strftime("%H:%M:%S"), f"[{bot_label()}]" if CUR_BOT else "", *a, flush=True)


# -------------------------------------------- single Saved Messages log
# ONE message, kept to the latest LOG_KEEP entries (edited every time).
LOG_MARK = "🪙 TON Click log"
ENTRY_SEP = "\n───\n"


async def find_log_msg():
    for kwargs in ({"filter": InputMessagesFilterPinned}, {"search": "TON Click log"}, {}):
        try:
            async for m in client.iter_messages("me", limit=100 if not kwargs else 10, **kwargs):
                if m and (m.raw_text or "").startswith(LOG_MARK):
                    return m
        except Exception:
            pass
    return None


async def push_log(text):
    stamp = time.strftime("%d %b %H:%M")
    entry = f"[{stamp}] {text}"
    existing = await find_log_msg()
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


async def report(text):
    log("problem recorded in the Saved Messages log")
    await push_log(f"⚠️ {text}")        # bugs/errors go in the same 10-entry log


# ---------------------------------------------------------------- helpers
def buttons(m):
    if not m or not m.buttons:
        return []
    return [b for row in m.buttons for b in row]


def has_inline(m):
    return bool(m) and isinstance(m.reply_markup, types.ReplyInlineMarkup)


def find_btn(m, words, reply_kb=None):
    for b in buttons(m):
        if reply_kb is not None and isinstance(b.button, types.KeyboardButton) != reply_kb:
            continue
        if any(w in b.text.lower() for w in words):
            return b
    return None


def pick_link_button(m):
    """The task's URL button ('Go to Bot' / 'Go to website'), never Report/Skip."""
    urls = [b for b in buttons(m) if b.url]
    if not urls:
        return None
    pref = [b for b in urls if any(
        w in b.text.lower() for w in ("go to", "website", "visit", "open", "start", "link", "bot"))]
    return (pref or urls)[0]


def sig(m):
    return (m.id, m.edit_date, m.raw_text) if m else None


def describe(m):
    if not m:
        return "(no message)"
    bs = " | ".join(f"{b.text}{' -> url' if b.url else ''}" for b in buttons(m))
    return f"TEXT: {(m.raw_text or '')[:300]}\nBUTTONS: {bs or '-'}"


async def last_incoming(peer=None):
    peer = peer or bot()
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


def no_task(m):
    """Covers 'Sorry, there are no new ads available.' and similar replies."""
    if not has_inline(m):
        return True
    t = (m.raw_text or "").lower()
    return any(w in t for w in ("no more", "no ads", "no new ads", "no tasks",
                                 "not available", "no new"))


async def wait_reward(base_id, timeout=30):
    end = time.time() + timeout
    while True:
        for x in await client.get_messages(bot(), limit=8):
            if x.out or x.id <= base_id:
                continue
            t = x.raw_text or ""
            if re.search(r"earned|congrat|reward|\+\s*[0-9]", t, re.I):
                mm = re.search(r"([0-9]*\.[0-9]+|[0-9]+)\s*([A-Za-z]{2,6})", t)
                return (float(mm.group(1)), mm.group(2).upper()) if mm else (0.0, "")
        if time.time() > end:
            return None
        await asyncio.sleep(2)


# ---------------------------------------------------------------- bot links
def parse_tg(url):
    u = urlparse(url)
    q = parse_qs(u.query)
    if u.scheme == "tg":
        if "domain" in q:
            return q["domain"][0], q.get("start", [None])[0]
        return None
    path = u.path.strip("/")
    if path and not path.startswith(("+", "joinchat")):
        return path.split("/")[0], q.get("start", [None])[0]
    return None


async def resolve_tg(url):
    if TG_RE.match(url):
        return url
    import aiohttp
    cur = url
    async with aiohttp.ClientSession(headers=UA) as s:
        for _ in range(6):
            async with s.get(
                cur, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=20)
            ) as r:
                loc = r.headers.get("Location")
                if not loc:
                    return cur
                cur = loc if loc.startswith("http") else url.rsplit("/", 1)[0] + "/" + loc
                if TG_RE.match(cur):
                    return cur
    return cur


async def start_bot(link, timeout=25):
    p = parse_tg(await resolve_tg(link))
    if not p:
        raise RuntimeError("link is not a bot link")
    name, start = p
    sent = await client.send_message(name, f"/start {start}" if start else "/start")
    end = time.time() + timeout
    while time.time() < end:
        await asyncio.sleep(2)
        new = [x for x in await client.get_messages(name, limit=5)
               if not x.out and x.id > sent.id]
        if new:
            await asyncio.sleep(2)   # let a multi-message reply finish arriving
            new = [x for x in await client.get_messages(name, limit=5)
                   if not x.out and x.id > sent.id]
            return name, new[0]      # whatever it sent is forwarded as-is
    return name, None


# ---------------------------------------------------------------- visiting
async def page_text(page):
    parts = []
    for fr in page.frames:
        try:
            parts.append(await fr.evaluate("document.body ? document.body.innerText : ''"))
        except Exception:
            pass
    return "\n".join(parts)


async def _safe_close(pg):
    try:
        await pg.close()
    except Exception:
        pass


async def visit_browser(url):
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True, args=["--no-sandbox", "--disable-blink-features=AutomationControlled"]
        )
        try:
            ctx = await browser.new_context(
                user_agent=UA["User-Agent"], viewport={"width": 412, "height": 915},
                is_mobile=True, has_touch=True, locale="en-US",
            )
            await ctx.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            )
            page = await ctx.new_page()
            ctx.on("page", lambda pg: asyncio.ensure_future(_safe_close(pg)))
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            except Exception as e:
                log("page load problem (continuing):", type(e).__name__)

            t0, seen, tick = time.time(), False, 0
            while time.time() - t0 < VISIT_MAX_WAIT:
                await asyncio.sleep(3)
                tick += 1
                txt = await page_text(page)
                mm = re.search(r"(?:stay|wait).{0,15}?(\d+)\s*(?:second|sec)", txt, re.I)
                if mm:
                    seen = True
                    if int(mm.group(1)) <= 0:
                        break
                elif seen:
                    break
                elif time.time() - t0 >= VISIT_WAIT:
                    break
                if tick % 5 == 0:
                    try:
                        await page.mouse.wheel(0, 250)
                    except Exception:
                        pass
            await asyncio.sleep(random.randint(3, 6))
            return f"waited {int(time.time() - t0)}s, timer seen: {seen}"
        finally:
            await browser.close()


async def visit(url):
    try:
        return await visit_browser(url)
    except Exception as e:
        log("browser visit failed:", type(e).__name__)
        wait = VISIT_WAIT + random.randint(3, 15)
        await asyncio.sleep(wait)
        return f"browser failed ({type(e).__name__}), plain wait {wait}s"


# ---------------------------------------------------------------- menu
_menu_cache = {}
_sent_start = set()


async def find_menu_btn(keyword):
    for m in await client.get_messages(bot(), limit=40):
        if m.out:
            continue
        b = find_btn(m, [keyword], reply_kb=True)
        if b:
            return b
    return None


async def open_menu(keyword):
    text = _menu_cache.get((bot(), keyword))
    if not text:
        btn = await find_menu_btn(keyword)
        if not btn and bot() not in _sent_start:
            _sent_start.add(bot())
            prev = sig(await last_incoming())
            await client.send_message(bot(), "/start")
            await wait_change(prev, 20)
            btn = await find_menu_btn(keyword)
        if not btn:
            raise RuntimeError(f"menu button '{keyword}' not found")
        text = btn.text
        _menu_cache[(bot(), keyword)] = text
    prev = sig(await last_incoming())
    await client.send_message(bot(), text)
    return await wait_change(prev, 25)


# ---------------------------------------------------------------- handlers
async def h_visit(m):
    b = pick_link_button(m)
    if not b:
        raise RuntimeError("'Go to website' button not found")
    return await visit(b.url)


async def h_message_bot(m):
    b = pick_link_button(m)
    if not b:
        raise RuntimeError("'Go to Bot' button not found")
    name, reply = await start_bot(b.url)
    if not reply:
        old = [x for x in await client.get_messages(name, limit=10) if not x.out]
        reply = old[0] if old else None
    if not reply:
        raise RuntimeError(f"no message received from @{name}")
    await client.forward_messages(bot(), reply)
    await asyncio.sleep(random.randint(3, 5))


SECTIONS = [
    ("Bots", "message bots", h_message_bot, 0),
    ("Visit", "visit sites", h_visit, VISIT_MAX_WAIT + 60),
]


async def run_section(name, keyword, handler, reserve):
    tag = f"{bot_label()} {name}"
    done = paid = 0
    coin = ""
    earned = 0.0
    last = None
    for _ in range(MAX_TASKS):
        if time.time() - START > MAX_RUNTIME - reserve:
            log(f"[{name}] time limit reached, stopping this section")
            break
        m = await open_menu(keyword)
        if no_task(m):
            log(f"[{name}] no more tasks")
            break
        key = (m.id, m.raw_text)
        if key == last:
            await report(f"[{tag}] same task again, stopping\n{describe(m)}")
            break
        last = key
        try:
            await handler(m)
            done += 1
            res = await wait_reward(m.id, 30)
            if res is None:
                await report(f"[{tag}] no reward message seen after the task\n{describe(m)}")
            else:
                paid += 1
                earned += res[0]
                coin = coin or res[1]
            log(f"[{name}] task {done} done")
        except Exception as e:
            await report(f"[{tag}] error: {e}\n{describe(m)}")
            break
        await asyncio.sleep(random.randint(3, 8))
    stats[(bot_label(), name)] = (done, paid, earned, coin)


def summary_text():
    by_bot = {}
    for (label, name), v in stats.items():
        by_bot.setdefault(label, []).append((name,) + v)
    lines = []
    for label, items in by_bot.items():
        parts = " · ".join(f"{n} {d}/{p}" for n, d, p, e, c in items)
        total = sum(e for _, _, _, e, _ in items)
        coin = next((c for *_, c in items if c), "")
        lines.append(f"{label}: {parts} · +{total:.8g} {coin}".rstrip())
    return "✅ " + "\n".join(lines)


async def main():
    await client.connect()
    if not await client.is_user_authorized():
        print("SESSION_STRING is invalid or expired")
        sys.exit(1)
    global CUR_BOT
    try:
        log(f"{len(BOTS)} bot(s)")
        for b in BOTS:
            CUR_BOT = b
            for name, kw, h, reserve in SECTIONS:
                try:
                    await run_section(name, kw, h, reserve)
                except Exception as e:
                    await report(f"[{bot_label()} {name}] crashed: {e}")
        if stats:
            await push_log(summary_text())
        log("summary:", {f"{k[0]}-{k[1]}": v[:2] for k, v in stats.items()})
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
