"""
Telegram task runner (Telethon).
All private values come from environment variables / GitHub Secrets.
Nothing private is stored in this file.
"""
import asyncio
import contextlib
import os
import random
import re
import sys
import time
import traceback
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urljoin, urlparse

import aiohttp
from telethon import TelegramClient, errors, types
from telethon.sessions import StringSession
from telethon.tl.functions.channels import (
    GetParticipantRequest,
    JoinChannelRequest,
    LeaveChannelRequest,
)
from telethon.tl.functions.messages import DeleteChatUserRequest, ImportChatInviteRequest
from telethon.tl.types import InputMessagesFilterPinned

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION = os.environ["SESSION_STRING"]
BOTS = [x.strip().lstrip("@") for x in os.environ["TARGET_BOT"].split(",") if x.strip()]  # secret, comma separated
VISIT_PARALLEL = int(os.getenv("VISIT_PARALLEL", "3"))     # browsers open at the same time
LEAVE_AFTER_HOURS = float(os.getenv("LEAVE_AFTER_HOURS") or "24")  # 0 = never leave
MAX_QUEUE = 80                                            # size limit of the auto-leave list
JITTER = int(os.getenv("JITTER_MAX", "0"))                # random start delay (sec)
MAX_TASKS = int(os.getenv("MAX_TASKS", "15"))             # max tasks per section per run
MAX_RUNTIME = int(os.getenv("MAX_RUNTIME", "1380"))       # no new task after this many sec
VISIT_WAIT = int(os.getenv("VISIT_WAIT", "120"))          # stay time after "Open Link"
VISIT_MAX_WAIT = int(os.getenv("VISIT_MAX_WAIT", "300"))  # max time on one visit page (sec)
LOG_KEEP = int(os.getenv("LOG_KEEP", "3000"))             # max chars kept in the log message
TZ = timezone(timedelta(hours=float(os.getenv("TZ_OFFSET", "5.5"))))  # Sri Lanka

NO_TASK_WORDS = ("no more", "no ads", "no tasks", "not available", "no new")
UA = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36"
}
TG_RE = re.compile(r"^(https?://(t|telegram)\.me/|tg://)", re.I)

client = TelegramClient(StringSession(SESSION), API_ID, API_HASH)
START = time.time()
stats = {}
cur_bot = ContextVar("cur_bot")        # bot handled by the current task
cur_idx = ContextVar("cur_idx", default=0)


def bot():
    return cur_bot.get()


def bot_label():
    """Short private label for the Saved Messages log, e.g. BTC / SHIBA / LTC."""
    return re.sub(r"(?i)^clickbee|bot$", "", bot()) or "main"
visit_info = {}      # bot -> short description of its last visit (for the log)


def log(*a):
    tag = f"[b{cur_idx.get()}]" if cur_idx.get() else ""
    print(time.strftime("%H:%M:%S"), tag, *a, flush=True)


# ------------------------------------------------- single Saved Messages log
# ONE message in Saved Messages is edited on every run (no new messages).
LOG_MARK = "📒 Task runner log"
pending = []


def note(text):
    pending.append(str(text)[:700])


async def find_log_msg():
    def ok(m):
        return m is not None and (m.raw_text or "").startswith(LOG_MARK)

    for kwargs in ({"filter": InputMessagesFilterPinned}, {"search": "Task runner log"}, {}):
        try:
            async for m in client.iter_messages("me", limit=100 if not kwargs else 10, **kwargs):
                if ok(m):
                    return m
        except Exception:
            pass
    return None


async def flush_log():
    if not pending:
        return
    block = f"[{datetime.now(TZ).strftime('%d %b %H:%M')}]\n" + "\n".join(pending)
    pending.clear()
    existing = await find_log_msg()
    old = (existing.raw_text or "")[len(LOG_MARK):].strip() if existing else ""
    text = f"{old}\n\n{block}" if old else block
    if len(text) > LOG_KEEP:                      # keep only the newest part
        text = text[-LOG_KEEP:]
        i = text.find("\n\n[")
        if i != -1:
            text = text[i + 2:]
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


def has_inline(m):
    return bool(m) and isinstance(m.reply_markup, types.ReplyInlineMarkup)


def find_btn(m, words, reply_kb=None):
    for b in buttons(m):
        if reply_kb is not None:
            if isinstance(b.button, types.KeyboardButton) != reply_kb:
                continue
        t = b.text.lower()
        if any(w in t for w in words):
            return b
    return None


async def find_recent_btn(words, limit=8):
    for m in await client.get_messages(bot(), limit=limit):
        if m.out:
            continue
        b = find_btn(m, words)
        if b:
            return b
    return None


async def find_task_btn(m, words):
    """Look for a button on the task message itself (fresh copy) first."""
    try:
        cur = await client.get_messages(bot(), ids=m.id)
    except Exception:
        cur = None
    for x in (cur, m):
        b = find_btn(x, words) if x else None
        if b:
            return b
    return await find_recent_btn(words)


def sig(m):
    return (m.id, m.edit_date, m.raw_text) if m else None


def describe(m):
    if not m:
        return "(no message)"
    bs = " | ".join(f"{b.text}{' -> url' if b.url else ''}" for b in buttons(m))
    return f"TEXT: {(m.raw_text or '')[:400]}\nBUTTONS: {bs or '-'}"


async def report(text, m=None):
    msg = f"⚠️ {text}"
    if m is not None:
        msg += "\n" + describe(m)
    log("problem recorded in the Saved Messages log")
    note(msg)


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


async def press_check(m):
    """Anti-bot check: several ✖️ buttons and one ✔️ -> press the ✔️."""
    if not m:
        return m
    bs = buttons(m)
    if any(("✖" in b.text or "❌" in b.text) for b in bs):
        ok = [b for b in bs if ("✔" in b.text or "✅" in b.text)]
        if ok:
            log("check message found, pressing the tick")
            await safe_click(ok[0])
            await asyncio.sleep(2)
            return await last_incoming()
    return m


def no_task(m):
    if not has_inline(m):
        return True
    t = (m.raw_text or "").lower()
    return any(w in t for w in NO_TASK_WORDS)


async def wait_reward(base_id, timeout=30):
    """Wait for a 'You've earned X TRX' message newer than base_id."""
    end = time.time() + timeout
    while True:
        for x in await client.get_messages(bot(), limit=8):
            if x.out or x.id <= base_id:
                continue
            t = x.raw_text or ""
            if re.search(r"earned|congratulations", t, re.I):
                mm = re.search(r"earned\s*([0-9]*\.[0-9]+|[0-9]+)\s*([A-Za-z]{2,6})", t, re.I)
                return (float(mm.group(1)), mm.group(2).upper()) if mm else (0.0, "")
        if time.time() > end:
            return None
        await asyncio.sleep(2)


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


def pick_link_button(m):
    """The task's URL button (never 'Skip', which is a callback button)."""
    urls = [b for b in buttons(m) if b.url]
    if not urls:
        return None
    pref = [b for b in urls
            if any(w in b.text.lower() for w in ("open", "join", "start", "visit", "link"))]
    return (pref or urls)[0]


async def first_link(m):
    """URL of the task button. If the task only has callback buttons, press
    the first one that is not Skip/Joined/Started and read the new message."""
    b = pick_link_button(m)
    if b:
        return b.url, m
    for b in buttons(m):
        t = b.text.lower()
        if any(w in t for w in ("skip", "joined", "started", "visited", "done", "verify", "check")):
            continue
        prev = sig(m)
        await safe_click(b)
        m2 = await wait_change(prev, 15) or await last_incoming()
        b2 = pick_link_button(m2)
        if b2:
            return b2.url, m2
        break
    return None, m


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


async def page_text(page):
    """Visible text of the page and all its frames."""
    parts = []
    for fr in page.frames:
        try:
            parts.append(await fr.evaluate("document.body ? document.body.innerText : ''"))
        except Exception:
            pass
    return "\n".join(parts)


async def _close_page(pg):
    try:
        await pg.close()
    except Exception:
        pass


async def visit_browser(url):
    """Open the link in a real (headless) browser so the page's JavaScript
    countdown ("Stay on this page for N seconds") runs. Returns a short info text."""
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
        )
        try:
            ctx = await browser.new_context(
                user_agent=UA["User-Agent"],
                viewport={"width": 412, "height": 915},
                is_mobile=True,
                has_touch=True,
                locale="en-US",
            )
            await ctx.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            )
            page = await ctx.new_page()
            ctx.on("page", lambda pg: asyncio.ensure_future(_close_page(pg)))  # close popups
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            except Exception as e:
                log("page load problem (continuing):", type(e).__name__)

            t0 = time.time()
            seen, first, remaining, tick = False, "", None, 0
            while time.time() - t0 < VISIT_MAX_WAIT:
                await asyncio.sleep(3)
                tick += 1
                txt = await page_text(page)
                mm = re.search(r"stay on this page for\s*(\d+)", txt, re.I)
                if mm:
                    seen = True
                    remaining = int(mm.group(1))
                    if not first:
                        first = " ".join(txt.split())[:100]
                    if remaining <= 0:
                        break
                elif seen:
                    break                     # banner gone -> timer finished
                elif time.time() - t0 >= VISIT_WAIT:
                    break                     # no timer text found: waited long enough
                if tick % 5 == 0:             # small activity so the page counts the visit
                    try:
                        await page.mouse.wheel(0, 250)
                    except Exception:
                        pass
            await asyncio.sleep(random.randint(3, 6))
            final = " ".join((await page_text(page)).split())[:100]
            waited = int(time.time() - t0)
            return f"[Visit page] timer seen: {seen}; waited {waited}s; first: '{first}'; end: '{final}'"
        finally:
            await browser.close()


async def visit_plain(url):
    """Fallback: plain HTTP request (no JavaScript) + fixed wait."""
    try:
        async with aiohttp.ClientSession(headers=UA) as s:
            async with s.get(
                url, allow_redirects=True, timeout=aiohttp.ClientTimeout(total=30)
            ) as r:
                await r.read()
    except Exception as e:
        log("visit request error (continuing):", type(e).__name__)
    wait = VISIT_WAIT + random.randint(3, 15)
    log(f"staying on the site {wait}s (plain request)")
    await asyncio.sleep(wait)


async def visit(url):
    try:
        visit_info[bot()] = await visit_browser(url)
        log("visit finished (browser)")
        return
    except Exception as e:
        log("browser visit failed, using plain request:", type(e).__name__)
        visit_info[bot()] = f"[Visit page] browser failed: {type(e).__name__}, plain request used"
    await visit_plain(url)


# ------------------------------------------- auto-leave (joined channels)
# Chats joined by this script are remembered in ONE Saved Messages message and
# left again after LEAVE_AFTER_HOURS. Chats you were already in are never touched.
QUEUE_MARK = "🗂 Auto-leave list"
leave_queue = []      # [kind ("ch"/"gr"), chat id, access hash, joined unix time]
queue_msg = None


async def find_marked(mark, search):
    def ok(m):
        return m is not None and (m.raw_text or "").startswith(mark)

    for kwargs in ({"filter": InputMessagesFilterPinned}, {"search": search}, {}):
        try:
            async for m in client.iter_messages("me", limit=100 if not kwargs else 10, **kwargs):
                if ok(m):
                    return m
        except Exception:
            pass
    return None


async def load_queue():
    global queue_msg
    queue_msg = await find_marked(QUEUE_MARK, "Auto-leave list")
    leave_queue.clear()
    if queue_msg:
        for line in (queue_msg.raw_text or "").splitlines()[1:]:
            parts = line.strip().split(":")
            if len(parts) == 4:
                try:
                    leave_queue.append([parts[0], int(parts[1]), int(parts[2]), int(parts[3])])
                except ValueError:
                    pass


async def save_queue():
    global queue_msg
    text = QUEUE_MARK + " (managed by the script, do not edit)\n" + "\n".join(
        f"{k}:{i}:{h}:{t}" for k, i, h, t in leave_queue
    )
    try:
        if queue_msg:
            await client.edit_message("me", queue_msg, text)
        else:
            queue_msg = await client.send_message("me", text)
            try:
                await client.pin_message("me", queue_msg, notify=False)
            except Exception:
                pass
    except errors.MessageNotModifiedError:
        pass
    except Exception as e:
        log("could not save the auto-leave list:", type(e).__name__)


async def is_member(ent):
    """True if we are already in this chat. When unsure: True (never auto-leave)."""
    if not isinstance(ent, types.Channel):
        return True
    try:
        await client(GetParticipantRequest(ent, types.InputPeerSelf()))
        return True
    except errors.UserNotParticipantError:
        return False
    except Exception:
        return True


async def leave_entry(e):
    """Leave one chat. True = finished (drop it from the list), False = retry next run."""
    kind, cid, h, ts = e
    try:
        if kind == "ch":
            await client(LeaveChannelRequest(types.InputChannel(cid, h)))
        else:
            await client(DeleteChatUserRequest(cid, types.InputUserSelf()))
        return True
    except (errors.UserNotParticipantError, errors.ChannelPrivateError,
            errors.ChannelInvalidError, errors.ChatIdInvalidError,
            errors.PeerIdInvalidError):
        return True                      # already left / no longer exists
    except errors.FloodWaitError as ex:
        await asyncio.sleep(min(ex.seconds + 1, 60))
        return False
    except Exception as ex:
        log("leave problem:", type(ex).__name__)
        return time.time() - ts > 3 * 86400   # give up after 3 days


async def remember_chat(ent):
    if LEAVE_AFTER_HOURS <= 0:
        return
    if isinstance(ent, types.Channel):
        kind, cid, h = "ch", ent.id, int(ent.access_hash or 0)
    elif isinstance(ent, types.Chat):
        kind, cid, h = "gr", ent.id, 0
    else:
        return
    if any(e[0] == kind and e[1] == cid for e in leave_queue):
        return
    leave_queue.append([kind, cid, h, int(time.time())])
    if len(leave_queue) > MAX_QUEUE:     # list message is size limited: leave the oldest now
        await leave_entry(leave_queue.pop(0))
    await save_queue()


async def leave_expired():
    if LEAVE_AFTER_HOURS <= 0 or not leave_queue:
        return
    limit, now = LEAVE_AFTER_HOURS * 3600, time.time()
    keep, left = [], 0
    for e in leave_queue:
        if now - e[3] < limit:
            keep.append(e)
            continue
        if await leave_entry(e):
            left += 1
        else:
            keep.append(e)
        await asyncio.sleep(random.randint(2, 5))
    leave_queue[:] = keep
    await save_queue()
    if left:
        log(f"left {left} chat(s) after {LEAVE_AFTER_HOURS:g}h")
        note(f"🚪 left {left} chat(s) after {LEAVE_AFTER_HOURS:g}h")


async def join_channel(url):
    p = parse_tg(await resolve_tg(url))
    if not p:
        raise RuntimeError("button link is not a Telegram link")
    kind, val, _ = p
    try:
        if kind == "invite":
            res = await client(ImportChatInviteRequest(val))
            chats = getattr(res, "chats", None) or []
            if chats:
                await remember_chat(chats[0])
        else:
            ent = await client.get_entity(val)
            was_member = await is_member(ent)
            await client(JoinChannelRequest(ent))
            if not was_member:
                await remember_chat(ent)
    except errors.UserAlreadyParticipantError:
        pass
    except errors.FloodWaitError as e:
        await asyncio.sleep(e.seconds + 2)
        raise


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
    """Open t.me/<bot>?start=<param>: send /start <param> to that bot."""
    p = parse_tg(await resolve_tg(link))
    if not p or p[0] != "user":
        raise RuntimeError("link is not a bot link")
    _, name, start = p
    sent = await client.send_message(name, f"/start {start}" if start else "/start")
    return name, await bot_reply(name, sent.id)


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
    """Press a main-menu button. /start is sent only if the menu keyboard
    cannot be found, and at most once per run."""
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
    m = await wait_change(prev, 25)
    return await press_check(m)


# ---------------------------------------------------------------- handlers
async def h_visit(m):
    # buttons: "Skip" (callback) and "Open Link" (URL) -> use the URL one
    url, _ = await first_link(m)
    if not url:
        raise RuntimeError("'Open Link' button not found")
    await visit(url)            # open link, stay ~2 min, reward comes automatically


async def h_channel(m):
    url, _ = await first_link(m)
    if not url:
        raise RuntimeError("join-channel link button not found")
    await join_channel(url)
    await asyncio.sleep(random.randint(3, 6))
    b = await find_task_btn(m, ("joined", "done", "verify"))
    if not b:
        raise RuntimeError("'Joined' button not found")
    await safe_click(b)
    await asyncio.sleep(3)


async def h_bot(m):
    # step 1: "Start the Bot" URL button -> open that bot and send /start
    start_btn = pick_link_button(m)
    if not start_btn:
        raise RuntimeError("'Start the Bot' button not found")
    await start_bot(start_btn.url)
    await asyncio.sleep(random.randint(2, 4))

    # step 2: back on the reward bot, press "Started"
    started = await find_task_btn(m, ("started",))
    if not started:
        raise RuntimeError("'Started' button not found")
    prev = sig(await last_incoming())
    await safe_click(started)
    task2 = await wait_change(prev, 20) or await last_incoming()

    # step 3: the message "FORWARD a message from that bot" has a link -> open it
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
    await client.forward_messages(bot(), reply)
    await asyncio.sleep(random.randint(3, 5))


FAST_SECTIONS = [
    ("Channels", "join channels", h_channel, 0),
    ("Bots", "join bots", h_bot, 0),
]


async def run_section(name, keyword, handler, reserve, gate=None):
    label = bot_label()
    tag = f"{label} {name}"
    done = paid = errs = 0
    earned, coin = 0.0, ""
    last = None
    shown_unpaid = False
    for _ in range(MAX_TASKS):
        async with (gate or contextlib.nullcontext()):
            if time.time() - START > MAX_RUNTIME - reserve:
                log(f"[{name}] time limit reached, stopping this section")
                break
            m = await open_menu(keyword)
            if no_task(m):
                log(f"[{name}] no more tasks")
                break
            key = (m.id, m.raw_text)
            if key == last:
                await report(f"[{tag}] same task again, stopping", m)
                break
            last = key
            try:
                await handler(m)
                done += 1
                res = await wait_reward(m.id, 30)
                if res is None:
                    if not shown_unpaid:
                        shown_unpaid = True
                        extra = f"\n{visit_info.get(bot(), '')}" if name == "Visit" else ""
                        await report(f"[{tag}] no reward message seen after the task{extra}",
                                     await last_incoming())
                else:
                    paid += 1
                    earned += res[0]
                    coin = coin or res[1]
                log(f"[{name}] task {done} done")
                errs = 0
            except Exception as e:
                await report(f"[{tag}] error: {e}", m)
                errs += 1
                skip = find_btn(m, ("skip",))     # move on to the next task
                if skip and errs < 3:
                    await safe_click(skip)
                    await asyncio.sleep(2)
                else:
                    break
            await asyncio.sleep(random.randint(3, 8))
    stats[(label, name)] = (done, paid, earned, coin)


async def in_bot(i, name, fn, *args):
    """Run fn for one bot; the bot is stored in a ContextVar (task-local)."""
    cur_bot.set(name)
    cur_idx.set(i + 1)
    return await fn(*args)


async def fast_sections():
    for name, kw, h, reserve in FAST_SECTIONS:
        try:
            await run_section(name, kw, h, reserve)
        except Exception:
            await report(f"[{bot_label()} {name}] crashed:\n{traceback.format_exc()[-1200:]}")


async def visit_section(gate):
    try:
        await run_section("Visit", "visit sites", h_visit, VISIT_MAX_WAIT + 90, gate)
    except Exception:
        await report(f"[{bot_label()} Visit] crashed:\n{traceback.format_exc()[-1200:]}")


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
    if JITTER:
        delay = random.randint(0, JITTER)
        log(f"random start delay {delay}s")
        await asyncio.sleep(delay)
    await client.connect()
    if not await client.is_user_authorized():
        print("SESSION_STRING is invalid or expired")
        sys.exit(1)
    try:
        log(f"{len(BOTS)} bot(s)")
        try:
            await load_queue()
            await leave_expired()
        except Exception:
            await report(f"auto-leave step failed:\n{traceback.format_exc()[-600:]}")
        # 1) quick tasks (channels, bots): one bot after another
        for i, name in enumerate(BOTS):
            await asyncio.gather(in_bot(i, name, fast_sections))
        # 2) visit tasks (long timers): all bots at the same time, limited browsers
        gate = asyncio.Semaphore(VISIT_PARALLEL)
        await asyncio.gather(*[in_bot(i, name, visit_section, gate)
                               for i, name in enumerate(BOTS)])
        note(summary_text())
        log("summary:", {f"{k[0]}-{k[1]}": v[:2] for k, v in stats.items()})
    finally:
        try:
            await flush_log()
        finally:
            await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
