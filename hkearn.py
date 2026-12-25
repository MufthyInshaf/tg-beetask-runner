"""
HK Earn USDT bot (@hkearn_usdt_bot) task runner (Telethon).
Fully separate from main.py and rewardly.py - its own file, secret and
workflow, so it cannot affect those bots. All private values come from
environment variables / GitHub Secrets.

Automates: Daily reward, Visit sites, Start bots.
(Join Chats and View Posts are left out for now.)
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
BOT = os.environ["HKEARN_BOT"].strip().lstrip("@")        # secret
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


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# -------------------------------------------- single Saved Messages log
# ONE message, kept to the latest LOG_KEEP entries (edited every time).
LOG_MARK = "🪙 HK Earn log"
ENTRY_SEP = "\n───\n"


async def find_log_msg():
    for kwargs in ({"filter": InputMessagesFilterPinned}, {"search": "HK Earn log"}, {}):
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
    await push_log(f"⚠️ {text}")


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
    urls = [b for b in buttons(m) if b.url]
    if not urls:
        return None
    pref = [b for b in urls if any(
        w in b.text.lower() for w in ("go to", "website", "visit", "open", "start", "link"))]
    return (pref or urls)[0]


def sig(m):
    return (m.id, m.edit_date, m.raw_text) if m else None


def describe(m):
    if not m:
        return "(no message)"
    bs = " | ".join(f"{b.text}{' -> url' if b.url else ''}" for b in buttons(m))
    return f"TEXT: {(m.raw_text or '')[:300]}\nBUTTONS: {bs or '-'}"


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


def no_task(m):
    if not has_inline(m):
        return True
    t = (m.raw_text or "").lower()
    return any(w in t for w in ("no more", "no ads", "no tasks", "not available", "no new"))


async def wait_reward(base_id, timeout=30):
    end = time.time() + timeout
    while True:
        for x in await client.get_messages(BOT, limit=8):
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
            await asyncio.sleep(2)
            new = [x for x in await client.get_messages(name, limit=5)
                   if not x.out and x.id > sent.id]
            return name, new[0]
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


async def _safe_close(pg):
    try:
        await pg.close()
    except Exception:
        pass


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
    return await wait_change(prev, 25)


# ---------------------------------------------------------------- handlers
async def h_visit(m):
    b = pick_link_button(m)
    if not b:
        raise RuntimeError("'Go to website' button not found")
    return await visit(b.url)


async def h_bot(m):
    b = pick_link_button(m)
    if not b:
        raise RuntimeError("'Go to New Bot' button not found")
    name, reply = await start_bot(b.url)
    if not reply:
        old = [x for x in await client.get_messages(name, limit=10) if not x.out]
        reply = old[0] if old else None
    if not reply:
        raise RuntimeError(f"no message received from @{name}")
    await client.forward_messages(BOT, reply)
    await asyncio.sleep(random.randint(3, 5))


SECTIONS = [
    ("Bots", "start bots", h_bot, 0),
    ("Visit", "visit sites", h_visit, VISIT_MAX_WAIT + 60),
]


async def run_section(name, keyword, handler, reserve):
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
            await report(f"[{name}] same task again, stopping\n{describe(m)}")
            break
        last = key
        try:
            await handler(m)
            done += 1
            res = await wait_reward(m.id, 30)
            if res is None:
                await report(f"[{name}] no reward message seen after the task\n{describe(m)}")
            else:
                paid += 1
                earned += res[0]
                coin = coin or res[1]
            log(f"[{name}] task {done} done")
        except Exception as e:
            await report(f"[{name}] error: {e}\n{describe(m)}")
            break
        await asyncio.sleep(random.randint(3, 8))
    stats[name] = (done, paid, earned, coin)


async def daily_reward():
    """Attempt once per run; the bot itself enforces the 24h limit, so an
    'already claimed' / 'locked' reply is normal and not logged every time."""
    try:
        m = await open_menu("daily reward")
        if not m:
            return
        claim = find_btn(m, ("claim", "collect", "open", "get"))
        base_id = m.id
        if claim:
            await safe_click(claim)
            m2 = await wait_change(sig(m), 15) or m
        else:
            m2 = m
        text = (m2.raw_text or "")
        if re.search(r"already|wait|locked|come back|complete.*task", text, re.I) and \
           not re.search(r"earned|congrat|\+\s*[0-9]", text, re.I):
            log("[Daily] not available right now")
            return
        mm = re.search(r"([0-9]*\.[0-9]+|[0-9]+)\s*([A-Za-z]{2,6})", text)
        if mm:
            await push_log(f"✅ Daily reward claimed: {mm.group(1)} {mm.group(2).upper()}")
            log("[Daily] claimed", mm.group(1), mm.group(2).upper())
        else:
            res = await wait_reward(base_id, 15)
            if res:
                await push_log(f"✅ Daily reward claimed: {res[0]} {res[1]}")
                log("[Daily] claimed", res[0], res[1])
            else:
                log("[Daily] no reward text recognised")
    except Exception as e:
        await report(f"[Daily] error: {e}")


def summary_text():
    parts = [f"{n} {d}/{p}" for n, (d, p, _, _) in stats.items()]
    total = sum(v[2] for v in stats.values())
    coin = next((v[3] for v in stats.values() if v[3]), "")
    return "✅ " + " · ".join(parts) + f" · +{total:.8g} {coin}".rstrip()


async def main():
    await client.connect()
    if not await client.is_user_authorized():
        print("SESSION_STRING is invalid or expired")
        sys.exit(1)
    try:
        any_done = False
        for name, kw, h, reserve in SECTIONS:
            try:
                await run_section(name, kw, h, reserve)
                if stats.get(name, (0,))[0] > 0:
                    any_done = True
            except Exception as e:
                await report(f"[{name}] crashed: {e}")
        if any_done:            # daily reward unlocks after 1 completed job
            await daily_reward()
        else:
            log("no job completed this run, skipping Daily reward")
        if stats:
            await push_log(summary_text())
        log("summary:", {k: v[:2] for k, v in stats.items()})
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
